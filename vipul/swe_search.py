"""Find jobs at configured companies by location and title."""

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from ats_scrapers import find_company
from ats_scrapers.scrapers import get_scraper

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
            name, match_index = entry, 0
        elif isinstance(entry, dict):
            name = entry.get("name")
            match_index = entry.get("match_index", 0)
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
        companies.append(Company(name.strip(), match_index))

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


def scrape_company(company: Company, positions: Sequence[str]) -> None:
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
    slug = row.get("slug") or row.get("company_slug") or ""
    url = row.get("url") or ""
    target = str(slug) if str(slug).lower() != "nan" and slug else str(url)
    if not target:
        print(f"No ATS slug or URL found for '{company.name}'", file=sys.stderr)
        return

    scraper = get_scraper(row.get("ats"), target)
    fetch_fn = getattr(scraper, "fetch", None) or getattr(scraper, "scrape", None)
    if fetch_fn is None:
        raise AttributeError(f"Scraper for '{company.name}' has no fetch or scrape method")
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
        scrape_company(company, positions)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
