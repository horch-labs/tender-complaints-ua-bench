"""Build complaint-prediction tasks from a tender downloaded by fetch_tender.py.

Usage:
    uv run src/make_task.py bench/UA-2026-10-29-013442-a [--cutoff review|submitted]

For every AMCU complaint (type == "complaint") with a final status, writes
    bench/<tenderID>/tasks/<complaintID>/
        case.md          what the agent sees: tender rendered as of the cutoff
        documents.jsonl  manifest rows the agent may read (published before cutoff)
        label.json       ground truth, never shown to the agent

Cutoff:
    review     complaint.reviewDate (AMCU hearing), incl. buyer's explanation
    submitted  complaint.dateSubmitted, what the complainant knew when filing
Note: complaint.date is the last status change (= decision time), never use it.
"""

import argparse
import json
from datetime import datetime
from pathlib import Path

FINAL_STATUSES = {"satisfied", "declined", "invalid", "mistaken", "stopped"}
COMPLAINT_HOLDERS = ("awards", "qualifications", "cancellations")


def ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def before(value: str | None, cutoff: datetime) -> bool:
    return value is not None and ts(value) < cutoff


def find_complaints(tender: dict):
    """Yield (json_path, holder, complaint) for every complaint in the tender."""
    for i, c in enumerate(tender.get("complaints", [])):
        yield f"complaints[{i}]", tender, c
    for key in COMPLAINT_HOLDERS:
        for i, holder in enumerate(tender.get(key, [])):
            for j, c in enumerate(holder.get("complaints", [])):
                yield f"{key}[{i}].complaints[{j}]", holder, c


def bidder_name(tender: dict, bid_id: str | None) -> str:
    for b in tender.get("bids", []):
        if b["id"] == bid_id:
            t = b["tenderers"][0]
            return f'{t["name"]} (ЄДРПОУ {t["identifier"]["id"]})'
    return "?"


def money(v: dict | None) -> str:
    if not v:
        return "-"
    vat = "з ПДВ" if v.get("valueAddedTaxIncluded") else "без ПДВ"
    return f'{v["amount"]:,.2f} {v["currency"]} {vat}'.replace(",", " ")


def award_status_at(award: dict, cutoff: datetime) -> str | None:
    """Award status as it was at the cutoff, or None if it did not exist yet."""
    if not before(award.get("period", {}).get("startDate"), cutoff):
        return None
    if not before(award.get("complaintPeriod", {}).get("startDate"), cutoff):
        return "pending"
    if not ts(award["date"]) > cutoff:
        return award["status"]
    # Status changed after the cutoff (e.g. award cancelled after a satisfied
    # complaint): reconstruct the decision from the qualification flags.
    return "active" if award.get("qualified") and award.get("eligible") else "unsuccessful"


# ---------------------------------------------------------------- rendering


def render_tender(t: dict) -> list[str]:
    pe = t["procuringEntity"]
    out = [
        "## 1. Закупівля",
        f'- Ідентифікатор: {t["tenderID"]}',
        f'- Предмет: {t["title"].strip()}',
        f'- Процедура: {t["procurementMethodType"]}, категорія: {t.get("mainProcurementCategory")}',
        f'- Замовник: {pe["name"]} (ЄДРПОУ {pe["identifier"]["id"]})',
        f'- Очікувана вартість: {money(t.get("value"))}',
    ]
    if t.get("guarantee"):
        out.append(f'- Забезпечення тендерної пропозиції: {money(t["guarantee"])}')
    for key, label in [("enquiryPeriod", "Період уточнень"), ("tenderPeriod", "Подання пропозицій")]:
        p = t.get(key, {})
        out.append(f'- {label}: {p.get("startDate")} — {p.get("endDate")}')
    out.append("\n### Номенклатура")
    for it in t.get("items", []):
        cls = it.get("classification", {})
        out.append(
            f'- {it.get("description")} — {it.get("quantity")} {it.get("unit", {}).get("name", "")}, '
            f'ДК 021:2015 {cls.get("id")} {cls.get("description")}'
        )
    for m in t.get("milestones", []):
        out.append(f'- Умови оплати: {m.get("title")} / {m.get("code")}, {m.get("percentage")}%, {m.get("duration")}')
    return out


def render_criteria(t: dict) -> list[str]:
    out = ["## 2. Критерії (вимоги до учасників)"]
    for c in t.get("criteria", []):
        out.append(f'\n### {c["title"]} [{c.get("classification", {}).get("id")}]')
        if c.get("description"):
            out.append(c["description"])
        for g in c.get("requirementGroups", []):
            for r in g.get("requirements", []):
                if r.get("status", "active") != "active":
                    continue
                expected = r.get("expectedValue", r.get("expectedValues", r.get("minValue")))
                out.append(f'- Вимога: {r["title"]} (очікуване значення: {expected})')
    return out


def render_questions(t: dict, cutoff: datetime) -> list[str]:
    out = ["## 3. Запитання та відповіді"]
    for q in t.get("questions", []):
        if not before(q.get("date"), cutoff):
            continue
        out.append(f'\n### {q.get("title")} ({q["date"]})\n**Запитання:** {q.get("description")}')
        if before(q.get("dateAnswered"), cutoff):
            out.append(f'\n**Відповідь замовника ({q["dateAnswered"]}):** {q.get("answer")}')
        else:
            out.append("\n**Відповідь:** на момент зрізу відсутня")
    return out


def render_bids(t: dict, cutoff: datetime) -> list[str]:
    out = ["## 4. Тендерні пропозиції"]
    for b in t.get("bids", []):
        if not before(b.get("date"), cutoff):
            continue
        tenderer = b["tenderers"][0]
        values = [lv.get("value") for lv in b.get("lotValues", [])] or [b.get("value")]
        out.append(
            f'\n### {tenderer["name"]} (ЄДРПОУ {tenderer["identifier"]["id"]})\n'
            f'- Подано: {b["date"]}\n- Ціна: {", ".join(money(v) for v in values)}'
        )
        responses = b.get("requirementResponses", [])
        if responses:
            out.append("- Відповіді на критерії:")
            for r in responses:
                value = r.get("value", r.get("values"))
                out.append(f'  - {r["requirement"].get("title")}: {value}')
    return out


def render_awards(t: dict, cutoff: datetime) -> list[str]:
    out = ["## 5. Розгляд пропозицій (рішення замовника)"]
    for i, a in enumerate(t.get("awards", [])):
        status = award_status_at(a, cutoff)
        if status is None:
            continue
        out.append(
            f'\n### Рішення #{i + 1}: {bidder_name(t, a.get("bid_id"))}\n'
            f'- Статус на момент зрізу: {status}\n- Ціна: {money(a.get("value"))}\n'
            f'- Розгляд розпочато: {a.get("period", {}).get("startDate")}'
        )
        if status != "pending":
            out.append(f'- Рішення прийнято: {a["complaintPeriod"]["startDate"]}')
            out.append(f'- Строк оскарження: до {a["complaintPeriod"].get("endDate")}')
            if a.get("title") or a.get("description"):
                out.append(f'- Підстави відхилення: {a.get("title") or ""}\n  {a.get("description") or ""}'.rstrip())
        for m in a.get("milestones", []):
            if before(m.get("date"), cutoff):
                out.append(
                    f'\n**Вимога про усунення невідповідностей ({m.get("code")})** '
                    f'від {m["date"]}, строк до {m.get("dueDate")}:\n\n{m.get("description")}'
                )
    return out


def render_complaint(c: dict, cutoff: datetime, heading: str) -> list[str]:
    out = [
        heading,
        f'- Ідентифікатор: {c["complaintID"]}',
        f'- Скаржник: {c.get("author", {}).get("name")} '
        f'(ЄДРПОУ {c.get("author", {}).get("identifier", {}).get("id")})',
        f'- Подано: {c.get("dateSubmitted")}',
        f'- Заголовок: {c.get("title")}',
    ]
    if before(c.get("dateAccepted"), cutoff):
        out.append(f'- Прийнято до розгляду: {c["dateAccepted"]}')
    if c.get("reviewDate") and ts(c["reviewDate"]) <= cutoff:
        out.append(f'- Розгляд: {c["reviewDate"]}, {c.get("reviewPlace")}')
    if c.get("description"):
        out.append(f'\n{c["description"]}')
    for o in sorted(c.get("objections", []), key=lambda o: o.get("sequenceNumber", 0)):
        cls = o.get("classification", {})
        out.append(f'\n#### Пункт скарги {o.get("sequenceNumber", "")}: {o.get("title")}')
        out.append(f'- Класифікація: {cls.get("description")} [{cls.get("scheme")}:{cls.get("id")}]')
        for arg in o.get("arguments", []):
            out.append(f'\n**Аргумент:**\n{arg.get("description")}')
            for ev in arg.get("evidences", []):
                desc = f' — {ev["description"]}' if ev.get("description") else ""
                doc = f' (doc_id {ev["relatedDocument"]})' if ev.get("relatedDocument") else ""
                out.append(f'- Доказ: {ev.get("title")}{desc}{doc}')
        for r in o.get("requestedRemedies", []):
            out.append(f'\n**Вимога скаржника ({r.get("type")}):** {r.get("description")}')
    posts = [p for p in c.get("posts", []) if before(p.get("datePublished"), cutoff)]
    if posts:
        out.append("\n#### Пояснення та листування під час розгляду")
        for p in posts:
            out.append(f'- {p["datePublished"]} [{p.get("author")}] {p.get("title")}: {p.get("description")}')
    if before(c.get("tendererActionDate"), cutoff):
        out.append(f'\n**Дії замовника ({c["tendererActionDate"]}):** {c.get("tendererAction")}')
    return out


def render_other_complaints(t: dict, target_id: str, cutoff: datetime) -> list[str]:
    out = []
    for path, _, c in find_complaints(t):
        if c["id"] == target_id or not before(c.get("dateSubmitted"), cutoff):
            continue
        line = f'- {c.get("complaintID")} [{c.get("type")}] {path}: {c.get("title")} (подано {c["dateSubmitted"]})'
        decided = c.get("dateDecision") or c.get("dateAnswered")
        line += f', результат: {c["status"]}' if before(decided, cutoff) else ", на розгляді"
        out.append(line)
    return ["## 7. Інші скарги/вимоги у цій закупівлі", *out] if out else []


def render_documents(docs: list[dict]) -> list[str]:
    out = [
        "## 8. Доступні документи",
        "Файли відносно теки закупівлі. Підписи (.p7s) не включено.\n",
        "| doc_id | версія | опубліковано | хто | етап | назва |",
        "|---|---|---|---|---|---|",
    ]
    for d in sorted(docs, key=lambda d: d["date_published"]):
        out.append(
            f'| {d["doc_id"]} | {d["version"]} | {d["date_published"][:16]} | '
            f'{d["uploader"]} | {d["stage"]} | {d["title"]} |'
        )
    return out


# ---------------------------------------------------------------- task build


def build_task(tender_dir: Path, path: str, holder: dict, c: dict, mode: str,
               tender: dict, manifest: list[dict]) -> Path | None:
    cutoff_raw = c.get("reviewDate") if mode == "review" else c.get("dateSubmitted")
    if not cutoff_raw:
        print(f'  skip {c["complaintID"]}: no {mode} date')
        return None
    cutoff = ts(cutoff_raw)

    docs = [
        d for d in manifest
        if before(d.get("date_published"), cutoff) and not d["is_signature"] and "error" not in d
    ]

    target = "закупівлю (умови тендерної документації)"
    if holder is not tender:
        kind = path.split("[")[0]
        target = f"рішення замовника ({kind}: {holder.get('id')})"
        if kind == "awards":
            target += f", учасник {bidder_name(tender, holder.get('bid_id'))}"

    lines = [
        f'# Справа: скарга {c["complaintID"]}',
        "",
        "Ви — член колегії Антимонопольного комітету України з розгляду скарг у сфері "
        "публічних закупівель. Нижче наведено матеріали закупівлі станом на момент зрізу. "
        "Визначте, чи буде скаргу задоволено (satisfied) чи відхилено (declined), "
        "та обґрунтуйте рішення щодо кожного пункту скарги.",
        "",
        f"- Момент зрізу: {cutoff_raw} ({mode})",
        f"- Предмет оскарження: {target}",
        "",
        *render_tender(tender), "",
        *render_criteria(tender), "",
        *render_questions(tender, cutoff), "",
        *render_bids(tender, cutoff), "",
        *render_awards(tender, cutoff), "",
        *render_complaint(c, cutoff, "## 6. Скарга, що розглядається"), "",
        *render_other_complaints(tender, c["id"], cutoff), "",
        *render_documents(docs),
    ]

    decision_docs = [
        d for d in manifest
        if d["json_path"].startswith(f"{path}.") and d["uploader"] == "amcu" and not d["is_signature"]
    ]
    label = {
        "complaintID": c["complaintID"],
        "tenderID": tender["tenderID"],
        "complaint_path": path,
        "status": c["status"],
        "rejectReason": c.get("rejectReason"),
        "rejectReasonDescription": c.get("rejectReasonDescription"),
        "decision": c.get("decision"),
        "dateSubmitted": c.get("dateSubmitted"),
        "dateAccepted": c.get("dateAccepted"),
        "reviewDate": c.get("reviewDate"),
        "dateDecision": c.get("dateDecision"),
        "tendererAction": c.get("tendererAction"),
        "objections": [
            {"id": o["id"], "title": o.get("title"),
             "remedies": [r.get("type") for r in o.get("requestedRemedies", [])]}
            for o in c.get("objections", [])
        ],
        "decision_documents": [
            {"doc_id": d["doc_id"], "version": d["version"], "title": d["title"],
             "date_published": d["date_published"], "file": d["file"]}
            for d in decision_docs
        ],
    }

    out = tender_dir / "tasks" / c["complaintID"]
    out.mkdir(parents=True, exist_ok=True)
    (out / "case.md").write_text("\n".join(lines) + "\n")
    with (out / "documents.jsonl").open("w") as f:
        for d in docs:
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
    (out / "label.json").write_text(json.dumps(label, ensure_ascii=False, indent=2))
    print(f'  {c["complaintID"]}: cutoff {cutoff_raw}, {len(docs)} docs, label={c["status"]} -> {out}')
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("tender_dir", type=Path)
    ap.add_argument("--cutoff", choices=["review", "submitted"], default="review")
    args = ap.parse_args()

    tender = json.loads((args.tender_dir / "tender.json").read_text())
    manifest = [json.loads(line) for line in (args.tender_dir / "manifest.jsonl").open()]
    print(tender["tenderID"])
    for path, holder, c in find_complaints(tender):
        if c.get("type") != "complaint" or c.get("status") not in FINAL_STATUSES:
            print(f'  skip {c.get("complaintID")}: type={c.get("type")} status={c.get("status")}')
            continue
        build_task(args.tender_dir, path, holder, c, args.cutoff, tender, manifest)


if __name__ == "__main__":
    main()
