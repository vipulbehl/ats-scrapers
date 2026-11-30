"""Run the SWE search script and capture its output."""

import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DATABASE_PATH = Path(__file__).with_name("swe_search.sqlite3")
DISCORD_MESSAGE_LIMIT = 1900
SUMMARY_PATTERN = re.compile(
    r"^(?P<company>.*): (?P<fetched>\d+) jobs fetched \| "
    r"(?P<matches>\d+) India title matches$"
)


def get_discord_webhook_url() -> str | None:
    env_path = Path(__file__).with_name(".env")
    if not env_path.is_file():
        return None

    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if separator and key.strip() == "DISCORD_WEBHOOK_URL":
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value or None
    return None


def get_swe_search_response() -> str:
    script_path = Path(__file__).with_name("swe_search.py")
    result = subprocess.run(
        [sys.executable, str(script_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def remove_previously_seen_jobs(
    response: str, database: sqlite3.Connection
) -> tuple[str, str, list[tuple[str, str]]]:
    output_lines = response.splitlines(keepends=True)
    notification_lines = output_lines.copy()
    output_counts: dict[int, tuple[str, str, int]] = {}
    notification_counts: dict[int, tuple[str, str, int]] = {}
    pending_jobs: list[tuple[str, str]] = []
    pending_job_set: set[tuple[str, str]] = set()
    current_company = None
    current_summary = None

    for index, line in enumerate(output_lines):
        content = line.rstrip("\r\n")
        summary = SUMMARY_PATTERN.match(content)
        if summary:
            current_company = summary.group("company")
            current_summary = index
            output_counts[index] = (
                current_company,
                summary.group("fetched"),
                0,
            )
            notification_counts[index] = (
                current_company,
                summary.group("fetched"),
                0,
            )
            continue

        if (
            not line.startswith("- ")
            or current_company is None
            or current_summary is None
        ):
            continue

        job_fields = content[2:].rsplit(" | ", 2)
        if len(job_fields) != 3:
            continue

        job_url = job_fields[2].strip()
        if not job_url or job_url.casefold() == "none":
            continue

        inserted = database.execute(
            """
            INSERT OR IGNORE INTO seen_jobs (company_name, job_portal_url)
            VALUES (?, ?)
            """,
            (current_company, job_url),
        ).rowcount
        if not inserted:
            output_lines[index] = ""
        else:
            company, fetched, count = output_counts[current_summary]
            output_counts[current_summary] = (company, fetched, count + 1)

        row = database.execute(
            """
            SELECT notified FROM seen_jobs
            WHERE company_name = ? AND job_portal_url = ?
            """,
            (current_company, job_url),
        ).fetchone()
        job_key = (current_company, job_url)
        if row is not None and not row[0] and job_key not in pending_job_set:
            pending_job_set.add(job_key)
            pending_jobs.append(job_key)
            company, fetched, count = notification_counts[current_summary]
            notification_counts[current_summary] = (
                company,
                fetched,
                count + 1,
            )
        else:
            notification_lines[index] = ""

    def update_summaries(
        lines: list[str], counts: dict[int, tuple[str, str, int]], label: str
    ) -> None:
        for index, (company, fetched, count) in counts.items():
            line = lines[index]
            ending = (
                "\r\n"
                if line.endswith("\r\n")
                else "\n" if line.endswith("\n") else ""
            )
            lines[index] = (
                f"{company}: {fetched} jobs fetched | "
                f"{count} {label} India title matches{ending}"
            )

    update_summaries(output_lines, output_counts, "new")
    update_summaries(notification_lines, notification_counts, "pending")
    return "".join(output_lines), "".join(notification_lines), pending_jobs


def send_discord_notification(message: str) -> bool:
    if not message.strip():
        return True
    webhook_url = get_discord_webhook_url()
    if not webhook_url:
        print(
            "DISCORD_WEBHOOK_URL is missing from vipul/.env; notification skipped.",
            file=sys.stderr,
        )
        return False

    remaining = message.strip()
    sent_count = 0
    while remaining:
        split_at = remaining.rfind("\n", 0, DISCORD_MESSAGE_LIMIT + 1)
        if split_at <= 0 and len(remaining) > DISCORD_MESSAGE_LIMIT:
            split_at = DISCORD_MESSAGE_LIMIT
        if split_at <= 0:
            chunk, remaining = remaining, ""
        else:
            chunk = remaining[:split_at]
            remaining = remaining[split_at:].lstrip("\n")

        request = Request(
            webhook_url,
            data=json.dumps({"content": chunk}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "PostmanRuntime/2.16.1",
                "Accept": "*/*",
                "Cache-Control": "no-cache",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=15):
                pass
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace").strip()
            message = (
                f"Discord webhook rejected the request "
                f"(HTTP {error.code} {error.reason})"
            )
            if detail:
                message = f"{message}: {detail}"
            raise RuntimeError(message) from None
        except URLError as error:
            raise RuntimeError(
                f"Could not reach the Discord webhook: {error.reason}"
            ) from None
        sent_count += 1
    print(f"Discord notification sent ({sent_count} message(s)).", file=sys.stderr)
    return True


def main() -> None:
    response = get_swe_search_response()
    with sqlite3.connect(DATABASE_PATH) as database:
        database.execute("BEGIN IMMEDIATE")
        database.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_jobs (
                company_name TEXT NOT NULL,
                job_portal_url TEXT NOT NULL,
                notified INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (company_name, job_portal_url)
            )
            """
        )
        columns = {
            row[1] for row in database.execute("PRAGMA table_info(seen_jobs)")
        }
        if "notified" not in columns:
            database.execute(
                "ALTER TABLE seen_jobs ADD COLUMN notified INTEGER NOT NULL DEFAULT 0"
            )

        new_response, notification_response, pending_jobs = (
            remove_previously_seen_jobs(response, database)
        )
        notification_message = notification_response
        if not pending_jobs:
            no_jobs_message = "No new matching job links were found this run."
            notification_message = (
                f"{no_jobs_message}\n\n{notification_response.strip()}"
                if notification_response.strip()
                else no_jobs_message
            )

        if send_discord_notification(notification_message) and pending_jobs:
            database.executemany(
                """
                UPDATE seen_jobs SET notified = 1
                WHERE company_name = ? AND job_portal_url = ?
                """,
                pending_jobs,
            )
        print(new_response, end="")


if __name__ == "__main__":
    main()
