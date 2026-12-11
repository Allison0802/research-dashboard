"""Import dated entries from logs at explicitly admitted project roots."""

from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from uuid import NAMESPACE_URL, uuid5

from .events import ingest_event
from .registry import is_admitted_project, list_projects, list_project_roots


LOG_NAMES = (
    "project_reports/PROJECT_LOG.md", "PROJECT_LOG.md", "CHANGES.md", "CHANGELOG.md",
    "WORKLOG.md", "STATUS.md",
)
# Legacy heading captures contribute to existing event IDs.
ENTRY = re.compile(r"^## (\d{4}-\d{2}-\d{2})\s*[—–:-]?\s*(.*)$", re.MULTILINE)
WORKLOG_ENTRY = re.compile(r"^## (\d{4}-\d{2}-\d{2})[ \t]*[—–:-]?[ \t]*(.*)$", re.MULTILINE)
WORKLOG_ITEM = re.compile(r"^-[ \t]*(?:Did|Decided)(?:[ \t]*\([^)]*\))?:[ \t]*(.*)$")
STATUS_STATE = re.compile(
    r"^\*\*State:\*\*[ \t]*([^\s·].*?)(?:[ \t]*·[ \t]*|[ \t]+)"
    r"_updated[ \t]+(\d{4}-\d{2}-\d{2})_[ \t]*$",
    re.MULTILINE | re.IGNORECASE,
)


def latest_log_entry(text: str, *, worklog: bool = False) -> dict | None:
    pattern = WORKLOG_ENTRY if worklog else ENTRY
    entries = list(pattern.finditer(text))
    valid = []
    for index, match in enumerate(entries):
        try:
            day = date.fromisoformat(match[1])
        except ValueError:
            continue
        end = entries[index + 1].start() if index + 1 < len(entries) else len(text)
        valid.append((day, match[2], text[match.end():end].strip()))
    if not valid:
        return None
    latest = max(item[0] for item in valid)
    daily = [(title, body) for day, title, body in valid if day == latest]
    title = (daily[0][0] or "Project log update") if len(daily) == 1 else f"{len(daily)} project updates recorded"
    if worklog and len(daily) == 1:
        heading, content = daily[0]
        label = heading.strip()
        title = re.sub(r"^\((.*)\)$", r"\1", label).strip() or "Project log update"
        if not label:
            for line in content.splitlines():
                item = WORKLOG_ITEM.match(line)
                if item:
                    title = item[1].strip()[:120].rstrip() or "Project log update"
                    break
    body = "\n\n".join(f"### {heading}\n{content}" for heading, content in daily)

    def section(pattern: str) -> str | None:
        if len(daily) != 1:
            return None
        match = re.search(rf"^### (?:{pattern})\s*\n(.*?)(?=^### |\Z)", body, re.MULTILINE | re.DOTALL | re.IGNORECASE)
        return " ".join(line.strip() for line in match[1].splitlines() if line.strip()) or None if match else None

    return {
        "date": latest.isoformat(), "title": title, "body": body,
        "current_step": section("Current step"), "purpose": section("Purpose"),
        "next_step": section("Remaining work|Next steps?|Next bounded work"),
    }


def status_entry(text: str) -> dict | None:
    state = STATUS_STATE.search(text)
    if not state:
        return None
    try:
        day = date.fromisoformat(state[2])
    except ValueError:
        return None

    lead, *sections = re.split(r"(?=^##[ \t]+)", text[state.end():], flags=re.MULTILINE)
    lead = lead.strip()
    selected = {}
    for section in sections:
        heading = section.partition("\n")[0]
        label = heading[2:].split("(", 1)[0].strip().casefold()
        if re.match(r"next steps\b", label):
            label = "next steps"
        if label in ("waiting on", "aim", "next steps"):
            selected.setdefault(label, section.strip())
    waiting = selected.get("waiting on", "")
    aim = selected.get("aim", "")
    next_steps = selected.get("next steps", "")
    return {
        "date": day.isoformat(), "title": f"Status: {state[1].strip()}",
        "body": "\n\n".join(part for part in (lead, waiting, next_steps) if part),
        "signature": json.dumps((state[0], lead, waiting, aim, next_steps)),
        "current_step": lead or None,
        "purpose": aim.partition("\n")[2].strip() or None,
        "next_step": next_steps.partition("\n")[2].strip() or None,
    }


def sync_project_logs(connection, *, dry_run: bool = False) -> list[dict]:
    receipts = []
    for project in list_projects(connection):
        if not is_admitted_project(project):
            continue
        for root in list_project_roots(connection, project["project_id"]):
            for name in LOG_NAMES:
                path = Path(root) / name
                if not path.is_file() or path.is_symlink():
                    continue
                try:
                    with path.open(encoding="utf-8") as source:
                        text = source.read(200_001)
                    if len(text) > 200_000:
                        continue
                    is_status = name == "STATUS.md"
                    entry = status_entry(text) if is_status else latest_log_entry(text, worklog=name == "WORKLOG.md")
                except (OSError, UnicodeError):
                    continue
                if entry is None:
                    continue
                signature = entry["signature"] if is_status else re.sub(r"\s+", " ", entry["date"] + "\n" + entry["body"])
                digest = hashlib.sha256(signature.encode()).hexdigest()
                event_id = str(uuid5(NAMESPACE_URL, f"dashboard-project-log:{project['project_id']}:{path}:{digest}"))
                if connection.execute("SELECT 1 FROM events WHERE event_id = ?", (event_id,)).fetchone():
                    continue
                receipt = {"project_id": project["project_id"], "path": str(path), "event_id": event_id, "status": "would_import" if dry_run else "imported"}
                receipts.append(receipt)
                if dry_run:
                    continue
                observed = datetime.combine(date.fromisoformat(entry["date"]), datetime.min.time(), tzinfo=timezone.utc)
                source_kind = "status snapshot" if is_status else "log"
                order_note = "" if is_status else "Same-day entries retain file order without assuming recency. "
                context = (
                    f"Project {source_kind} dated {entry['date']} records the following. "
                    "The source provides a date only; midnight UTC is an ordering convention, not an observed time. "
                    f"{order_note}Importing this {source_kind} does not independently validate analytical claims.\n\n{entry['body']}"
                )
                ingest_event(connection, {
                    "event_id": event_id, "project_id": project["project_id"],
                    "task_key": "project-log:" + name,
                    "event_type": "project_log_update", "importance": "Routine change",
                    "epistemic_status": "Observed", "what_changed": entry["title"],
                    "context": context,
                    "progress": {
                        "current_step": entry["current_step"] or entry["title"],
                        "purpose": entry["purpose"] or "Record dated project-log activity",
                        "next_step": entry["next_step"],
                    },
                    "next_action": entry["next_step"],
                    "source_session": "project-log:" + str(path), "observed_at": observed,
                    "evidence": [{"evidence_type": "project_log", "locator": str(path), "authority": 1}],
                })
    return receipts
