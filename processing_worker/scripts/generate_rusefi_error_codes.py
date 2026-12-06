from __future__ import annotations

import csv
import re
import sys
from collections import defaultdict
from pathlib import Path
from urllib.request import Request, urlopen

SOURCE_URL = (
    "https://raw.githubusercontent.com/rusefi/rusefi/master/"
    "firmware/controllers/algo/obd_error_codes.h"
)
OUTPUT_PATH = (
    Path(__file__).resolve().parents[1]
    / "dbt_cloudmetry"
    / "seeds"
    / "rusefi_error_codes.csv"
)
ENUM_PATTERN = re.compile(r"enum\s+class\s+ObdCode\s*:\s*uint16_t\s*\{")
ENTRY_PATTERN = re.compile(r"^\s*([A-Za-z_]\w*)\s*=\s*(\d+)\s*,?\s*(?://(.*))?$")
CSV_FIELDS = [
    "raw_code_id",
    "code_category",
    "code_name",
    "code_description_pl",
    "severity_level",
]


def fetch_source() -> str:
    request = Request(SOURCE_URL, headers={"User-Agent": "CloudMetry"})
    with urlopen(request, timeout=30) as response:  # noqa: S310
        return response.read().decode("utf-8")


def parse_enum(source: str) -> list[tuple[int, str, list[str]]]:
    enum_match = ENUM_PATTERN.search(source)
    if enum_match is None:
        raise ValueError(f"Could not find ObdCode enum in {SOURCE_URL}")

    entries: list[tuple[int, str, list[str]]] = []
    pending_doc: list[str] = []
    in_doc_comment = False
    for line in source[enum_match.end() :].splitlines():
        stripped = line.strip()
        if stripped == "};":
            break
        if in_doc_comment:
            if "*/" in stripped:
                pending_doc.append(stripped.split("*/", 1)[0].lstrip(" *"))
                in_doc_comment = False
            else:
                pending_doc.append(stripped.lstrip(" *"))
            continue
        if stripped.startswith("/**"):
            in_doc_comment = "*/" not in stripped
            comment = stripped[3:].split("*/", 1)[0].strip(" *")
            if comment:
                pending_doc.append(comment)
            continue
        if not stripped or stripped.startswith("//"):
            continue

        match = ENTRY_PATTERN.match(line)
        if match is None:
            raise ValueError(f"Unexpected line in ObdCode enum: {line!r}")

        name, raw_code, inline_comment = match.groups()
        comments = [comment.strip() for comment in pending_doc if comment.strip()]
        if inline_comment and inline_comment.strip():
            comments.append(inline_comment.strip())
        entries.append((int(raw_code), name, comments))
        pending_doc.clear()
    else:
        raise ValueError(f"ObdCode enum in {SOURCE_URL} is not terminated")

    if not entries:
        raise ValueError(f"No ObdCode values found in {SOURCE_URL}")
    return entries


def category_for(raw_code: int, names: list[str]) -> str:
    if raw_code == 0:
        return "ANY"
    if any(name.startswith("OBD_") for name in names):
        return "OBD"
    if 9000 <= raw_code <= 9999:
        return "RUNTIME"
    if 6000 <= raw_code <= 6999:
        return "RUSEFI"
    return "RUSEFI"


def description_for(raw_code: int, names: list[str], comments: list[str]) -> str:
    if comments:
        return " ".join(dict.fromkeys(comments))
    if raw_code == 0:
        return "Brak błędu / Praca normalna"
    return f"Kod diagnostyczny rusEFI: {' | '.join(names)} ({raw_code})."


def generate_csv(entries: list[tuple[int, str, list[str]]]) -> int:
    grouped: dict[int, list[tuple[str, list[str]]]] = defaultdict(list)
    for raw_code, name, comments in entries:
        grouped[raw_code].append((name, comments))

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT_PATH.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, lineterminator="\n")
        writer.writeheader()
        for raw_code, definitions in sorted(grouped.items()):
            names = list(dict.fromkeys(name for name, _ in definitions))
            comments = [
                comment
                for _, definition_comments in definitions
                for comment in definition_comments
            ]
            writer.writerow(
                {
                    "raw_code_id": raw_code,
                    "code_category": category_for(raw_code, names),
                    "code_name": " | ".join(names),
                    "code_description_pl": description_for(raw_code, names, comments),
                    "severity_level": "OK" if raw_code == 0 else "WARN",
                }
            )
    return len(grouped)


def main() -> None:
    entries = parse_enum(fetch_source())
    row_count = generate_csv(entries)
    sys.stdout.write(f"Wrote {row_count} rusEFI error-code rows to {OUTPUT_PATH}\n")


if __name__ == "__main__":
    main()
