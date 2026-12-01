"""Find jobs at configured companies by location and title."""

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence
from urllib.parse import quote, unquote
from urllib.request import Request, urlopen

from ats_scrapers import find_company
from ats_scrapers.scrapers import get_scraper

TURBOHIRE_API_URL = "https://thapi.azurewebsites.net"
TURBOHIRE_ORIGIN = "https://flipkart.turbohire.co"
TURBOHIRE_CAREER_URL = (
    "https://flipkart.turbohire.co/careerpage/"
    "4d757ba0-3d57-448a-b82c-238ed87ac90f"
)
INDIA_CITIES = (
    "india",
    "bengaluru",
    "bangalore",
    "noida",
    "mumbai",
    "hyderabad",
    "pune",
    "chennai",
    "gurugram",
    "gurgaon",
    "delhi",
)


@dataclass(frozen=True)
class Company:
    name: str
    match_index: int = 0
    turbohire_org_id: str | None = None


def _field(job, name: str, default=None):
    if isinstance(job, dict):
        return job.get(name, default)
    return getattr(job, name, default)


def is_india_job(job) -> bool:
    country_iso = str(_field(job, "country_iso") or "").strip().upper()
    if country_iso == "IN":
        return True

    loc_text = " ".join(
        str(_field(job, field) or "") for field in ("location", "region")
    ).lower()
    return any(token in loc_text for token in INDIA_CITIES)


def is_target_role(title: str | None, positions: Sequence[str]) -> bool:
    if not title:
        return False
    normalized_title = title.casefold()
    return any(
        position.strip().casefold() in normalized_title
        for position in positions
        if position.strip()
    )


def load_companies(config_path: Path) -> list[Company]:
    with config_path.open(encoding="utf-8") as config_file:
        config = json.load(config_file)

    if not isinstance(config, dict) or not isinstance(config.get("companies"), list):
        raise ValueError("Config must contain a 'companies' list")
    if not config["companies"]:
        raise ValueError("Config must contain at least one company")

    companies = []
    for entry in config["companies"]:
        if isinstance(entry, str):
            name, match_index, turbohire_org_id = entry, 0, None
        elif isinstance(entry, dict):
            name = entry.get("name")
            match_index = entry.get("match_index", 0)
            turbohire_org_id = entry.get("turbohire_org_id")
        else:
            raise ValueError("Each company must be a name or an object with a name")

        if not isinstance(name, str) or not name.strip():
            raise ValueError("Each company must have a non-empty name")
        if (
            isinstance(match_index, bool)
            or not isinstance(match_index, int)
            or match_index < 0
        ):
            raise ValueError(f"Invalid match_index for company '{name}'")
        if turbohire_org_id is not None and (
            not isinstance(turbohire_org_id, str) or not turbohire_org_id.strip()
        ):
            raise ValueError(f"Invalid turbohire_org_id for company '{name}'")
        companies.append(
            Company(
                name.strip(),
                match_index,
                turbohire_org_id.strip() if turbohire_org_id else None,
            )
        )

    return companies


def load_positions(config_path: Path) -> list[str]:
    with config_path.open(encoding="utf-8") as config_file:
        config = json.load(config_file)

    if not isinstance(config, dict) or not isinstance(config.get("positions"), list):
        raise ValueError("Config must contain a 'positions' list")
    if not config["positions"] or any(
        not isinstance(position, str) or not position.strip()
        for position in config["positions"]
    ):
        raise ValueError("Positions must contain non-empty title phrases")

    return [position.strip() for position in config["positions"]]


def _jobs_from_result(result):
    if isinstance(result, dict):
        return result.get("jobs") or []
    return getattr(result, "jobs", None) or result or []


def fetch_turbohire_jobs(org_id: str) -> list[dict[str, str]]:
    headers = {
        "Accept": "application/json",
        "Origin": TURBOHIRE_ORIGIN,
        "Referer": TURBOHIRE_CAREER_URL,
        "User-Agent": "Mozilla/5.0",
    }
    token_request = Request(
        f"{TURBOHIRE_API_URL}/api/token/noauth",
        headers=headers,
    )
    with urlopen(token_request, timeout=30) as response:
        token_payload = json.load(response)

    access_token = token_payload.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("TurboHire did not return a public access token")

    request_payload = {
        "SortByV2": {"Key": "PostedDate", "Order": 2},
        "BunitIds": {"Value": None, "FilterType": 0},
        "Experience": {"Value": None, "FilterType": 0},
        "JobTypes": {"Value": None, "FilterType": 0},
        "JobTypeV2": {"Value": None, "FilterType": 0},
        "Locations": {"Value": None, "FilterType": 0},
        "CreatedDate": {"Value": None, "FilterType": 0},
        "Compensation": {"Value": None, "FilterType": 0},
        "Skills": {"Value": None, "FilterType": 0},
        "Keyword": "",
        "ClientIds": {"Value": None, "FilterType": 0},
        "Department": "",
        "CustomFields": {},
    }
    jobs_url = (
        f"{TURBOHIRE_API_URL}/api/careerpagev2/filteredjobs"
        f"?orgId={quote(org_id, safe='')}&pageType=0"
    )
    jobs_request = Request(
        jobs_url,
        data=json.dumps(request_payload).encode("utf-8"),
        headers={
            **headers,
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urlopen(jobs_request, timeout=30) as response:
        response_payload = json.load(response)

    records = response_payload.get("Result")
    if not isinstance(records, list):
        raise ValueError("TurboHire returned an invalid job-list response")
    total = response_payload.get("Total")
    if isinstance(total, int) and total > len(records):
        raise RuntimeError(
            f"TurboHire returned {len(records)} of {total} jobs; "
            "pagination is required to fetch the rest"
        )

    jobs = []
    for record in records:
        if not isinstance(record, dict):
            continue
        job_id = record.get("JobIdObfuscated")
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("TurboHire returned a job without a public job ID")

        raw_location = record.get("Location") or ""
        try:
            locations = (
                json.loads(raw_location)
                if isinstance(raw_location, str)
                else raw_location
            )
        except json.JSONDecodeError:
            locations = raw_location
        if isinstance(locations, list):
            location = ", ".join(
                item["Address"]
                for item in locations
                if isinstance(item, dict) and isinstance(item.get("Address"), str)
            )
        else:
            location = str(locations)

        jobs.append(
            {
                "title": str(record.get("JobTitle") or ""),
                "location": location,
                "url": (
                    f"{TURBOHIRE_ORIGIN}/job/publicjobs/"
                    f"{quote(unquote(job_id), safe='')}"
                ),
            }
        )
    return jobs


def scrape_company(company: Company, positions: Sequence[str]) -> None:
    if company.turbohire_org_id:
        print(
            f"Using TurboHire for {company.name} "
            f"({TURBOHIRE_CAREER_URL})",
            file=sys.stderr,
            flush=True,
        )
        jobs = fetch_turbohire_jobs(company.turbohire_org_id)
    else:
        matches = find_company(company.name)
        if matches.empty:
            print(f"No company match found for '{company.name}'", file=sys.stderr)
            return
        if company.match_index >= len(matches):
            print(
                f"Match index {company.match_index} is out of range for "
                f"'{company.name}' ({len(matches)} matches)",
                file=sys.stderr,
            )
            return

        row = matches.iloc[company.match_index]
        ats = row.get("ats")
        slug = row.get("slug") or row.get("company_slug") or ""
        url = row.get("url") or ""
        if str(ats).casefold() == "workday":
            target = str(url)
        else:
            target = str(slug) if str(slug).lower() != "nan" and slug else str(url)
        if not target:
            print(f"No ATS slug or URL found for '{company.name}'", file=sys.stderr)
            return

        scraper_options: dict[str, object] = {}
        if str(ats).casefold() == "eightfold":
            scraper_options["include_descriptions"] = False
        print(
            f"Using {ats} for {company.name} ({target})",
            file=sys.stderr,
            flush=True,
        )
        scraper = get_scraper(ats, target, **scraper_options)
        fetch_fn = getattr(scraper, "fetch", None) or getattr(scraper, "scrape", None)
        if fetch_fn is None:
            raise AttributeError(
                f"Scraper for '{company.name}' has no fetch or scrape method"
            )
        jobs = _jobs_from_result(fetch_fn())
    filtered = [
        job
        for job in jobs
        if is_india_job(job) and is_target_role(_field(job, "title"), positions)
    ]

    print(
        f"{company.name}: {len(jobs)} jobs fetched | "
        f"{len(filtered)} India title matches"
    )
    for job in filtered:
        title = _field(job, "title")
        loc = _field(job, "location") or _field(job, "country_iso")
        job_url = _field(job, "url")
        print(f"- {title} | {loc} | {job_url}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).with_name("companies.json"),
        help="JSON file containing the companies to search",
    )
    args = parser.parse_args(argv)

    try:
        companies = load_companies(args.config)
        positions = load_positions(Path(__file__).with_name("positions.json"))
    except (OSError, json.JSONDecodeError, ValueError) as error:
        parser.error(str(error))

    for company in companies:
        print(f"Fetching jobs for {company.name}...", file=sys.stderr, flush=True)
        scrape_company(company, positions)
        print(f"Finished searching {company.name}.", file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
