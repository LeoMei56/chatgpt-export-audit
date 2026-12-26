from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unknown arguments, including private paths.
        self.exit(2, "Invalid command arguments. See --help for usage.\n")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    csv.field_size_limit(2_147_483_647)
    if not __debug__:
        raise SystemExit("Archive checks require normal Python without optimization")
    if os.name == "posix":
        os.umask(0o077)
    parser = PrivateParser(description="Verify archive integrity and generate a local report")
    parser.add_argument("archive", type=Path, nargs="?", default=Path("outputs/chatgpt-history-archive"))
    archive = parser.parse_args().archive.resolve()
    if not (archive / "BUILD_INFO.json").is_file() or not (archive / "chatgpt_history.sqlite").is_file():
        raise SystemExit("Expected an existing archive directory")
    for entry in archive.rglob("*"):
        if (entry.is_symlink() or not entry.resolve().is_relative_to(archive)
                or (not entry.is_dir() and (not entry.is_file() or entry.stat().st_nlink != 1))):
            raise SystemExit("Only local, unlinked archive files are supported")

    repro = archive / "reproducibility"


    def inside(root: Path, relative: str) -> Path:
        path = (root / relative).resolve()
        if not path.is_relative_to(archive):
            raise SystemExit("Archive reference outside the archive directory")
        return path


    def sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()


    def csv_count(path: Path) -> int:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return sum(1 for _ in csv.DictReader(handle))


    # Validate the existing manifest before considering a new report. Rewriting a
    # damaged archive's manifest would make a subsequent verification misleading.
    checksum_path = archive / "checksums.sha256"
    hashes = {}
    for line in checksum_path.read_text(encoding="utf-8").splitlines():
        digest, relative = line.split("  ", 1)
        path = inside(archive, relative)
        if path in hashes or not path.is_file() or sha256_file(path) != digest:
            raise SystemExit("Archive checksum mismatch. Keep the original export and rebuild separately.")
        hashes[path] = digest
    existing = {p.resolve() for p in archive.rglob("*") if p.is_file() and p.name != ".DS_Store"}
    allowed_new = {checksum_path, repro / "archive_quality_checks.ipynb"}
    if not hashes or existing - hashes.keys() - allowed_new:
        raise SystemExit("Unexpected files or empty manifest. Check the archive before validation.")

    connection = sqlite3.connect((archive / "chatgpt_history.sqlite").as_uri() + "?mode=ro", uri=True)
    integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    db_counts = {
        table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("conversations", "messages", "attachments", "assets", "conversation_topics", "knowledge_candidates")
    }
    canonical = connection.execute("SELECT COALESCE(SUM(is_canonical), 0) FROM messages").fetchone()[0]
    alternate = db_counts["messages"] - canonical
    fts_counts = {
        term: connection.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH ?", (term,)).fetchone()[0]
        for term in ("project", "example", "学习记录")
    }

    csv_counts = {
        "conversations": csv_count(archive / "csv" / "conversations.csv"),
        "messages": csv_count(archive / "csv" / "messages.csv"),
        "attachments": csv_count(archive / "csv" / "attachments.csv"),
        "assets": csv_count(archive / "csv" / "assets.csv"),
        "conversation_topics": csv_count(archive / "csv" / "conversation_topics.csv"),
        "knowledge_candidates": csv_count(archive / "csv" / "knowledge_candidates.csv"),
    }

    markdown_files = list((archive / "markdown" / "conversations").rglob("*.md"))
    html_files = list((archive / "html" / "conversations").glob("*.html"))
    conversation_paths_missing = []
    for md_path, html_path in connection.execute("SELECT markdown_path, html_path FROM conversations"):
        if not inside(archive, md_path).is_file():
            conversation_paths_missing.append(md_path)
        if not inside(archive, html_path).is_file():
            conversation_paths_missing.append(html_path)

    skip = json.loads((archive / "BUILD_INFO.json").read_text(encoding="utf-8"))["skip_assets"]
    asset_hash_mismatches = []
    asset_missing = []
    for relative_path, expected_sha in connection.execute("SELECT relative_path, sha256 FROM assets"):
        if skip:
            continue
        path = inside(archive, relative_path)
        if not path.exists():
            asset_missing.append(relative_path)
        elif sha256_file(path) != expected_sha:
            asset_hash_mismatches.append(relative_path)

    matched_attachment_missing = []
    for relative_path in connection.execute(
        "SELECT asset_relative_path FROM attachments WHERE match_status='matched'"
    ):
        if skip:
            continue
        if not relative_path[0] or not inside(archive, relative_path[0]).is_file():
            matched_attachment_missing.append(relative_path[0])

    knowledge_link_failures = []
    link_pattern = re.compile(r"\[[^\]]+\]\((\.\./[^)#]+\.md)(?:#(msg-[^)]+))?\)")
    for kb_path in (archive / "knowledge-base").glob("*.md"):
        text = kb_path.read_text(encoding="utf-8")
        for relative, anchor in link_pattern.findall(text):
            target = inside(kb_path.parent, relative)
            if not target.exists():
                knowledge_link_failures.append(f"{kb_path.name}: missing {relative}")
            elif anchor:
                target_text = target.read_text(encoding="utf-8")
                if f'id="{anchor}"' not in target_text:
                    knowledge_link_failures.append(f"{kb_path.name}: missing anchor {relative}#{anchor}")

    index_path = archive / "html" / "index.html"
    index_text = index_path.read_text(encoding="utf-8")
    match = re.search(r"const DATA=(.*?);const q=", index_text, flags=re.DOTALL)
    if not match:
        raise SystemExit("Could not locate DATA payload in html/index.html")
    index_records, _ = json.JSONDecoder().raw_decode(index_text, match.start(1))
    index_missing_targets = [row["href"] for row in index_records if not inside(index_path.parent, row["href"]).is_file()]

    notebook_path = repro / "archive_quality_checks.ipynb"
    if not notebook_path.is_file():
        raise SystemExit("Missing QA notebook. Run make_archive_qa_notebook.py first.")
    notebook = json.loads(notebook_path.read_text(encoding="utf-8"))
    notebook_code_cells = [cell for cell in notebook["cells"] if cell["cell_type"] == "code"]
    notebook_errors = [
        output for cell in notebook_code_cells for output in cell.get("outputs", [])
        if output.get("output_type") == "error"
    ]
    notebook_unexecuted = [cell for cell in notebook_code_cells if not isinstance(cell.get("execution_count"), int)]

    if knowledge_link_failures:
        raise SystemExit("Invalid knowledge links. Rebuild the archive in a separate directory.")

    expected = json.loads((archive / "BUILD_INFO.json").read_text(encoding="utf-8"))["quality"]
    assert integrity == "ok"
    assert db_counts == csv_counts
    assert connection.execute("PRAGMA foreign_key_check").fetchone() is None
    assert connection.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == db_counts["messages"]
    assert notebook_code_cells
    assert db_counts["conversations"] == csv_counts["conversations"] == len(markdown_files) == len(html_files) == len(index_records) == expected["conversation_count"]
    assert db_counts["messages"] == csv_counts["messages"] == expected["message_node_count"]
    assert db_counts["attachments"] == csv_counts["attachments"] == expected["attachment_reference_count"]
    assert db_counts["assets"] == csv_counts["assets"] == expected["asset_file_count"]
    assert canonical == expected["canonical_message_count"] and alternate == expected["alternate_message_count"]
    assert not conversation_paths_missing
    assert not asset_missing
    assert not asset_hash_mismatches
    assert not matched_attachment_missing
    assert not index_missing_targets
    assert not notebook_errors
    assert not notebook_unexecuted

    generator = Path(__file__).with_name("make_archive_qa_notebook.py")
    generator_copy = repro / generator.name
    if notebook_path not in hashes:
        # On first validation this new artifact is not covered by the build manifest.
        # Reproduce from the local generator, never executing code from the notebook.
        if not generator.is_file():
            raise SystemExit("Missing local make_archive_qa_notebook.py")
        verified = subprocess.run(
            [sys.executable, "-I", "-B", str(generator), str(archive), "--verify-only"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if verified.returncode:
            raise SystemExit("QA notebook verification failed")
    if not generator_copy.exists():
        shutil.copyfile(generator, generator_copy)
    elif sha256_file(generator) != sha256_file(generator_copy):
        raise SystemExit("QA generator version does not match this archive")
    total_bytes = sum(path.stat().st_size for path in archive.rglob("*") if path.is_file())
    report = f"""# Final validation report

## Outcome

All cross-format integrity checks passed.

## Reconciliation

| Check | Result |
| --- | ---: |
| Prior manifest entries verified | {len(hashes)} |
| SQLite integrity | `{integrity}` |
| Conversations in SQLite / CSV / Markdown / HTML / HTML index | {db_counts['conversations']} / {csv_counts['conversations']} / {len(markdown_files)} / {len(html_files)} / {len(index_records)} |
| Message nodes in SQLite / CSV | {db_counts['messages']} / {csv_counts['messages']} |
| Current-branch / alternate-branch messages | {canonical} / {alternate} |
| Attachment references in SQLite / CSV | {db_counts['attachments']} / {csv_counts['attachments']} |
| Exported assets in SQLite / CSV | {db_counts['assets']} / {csv_counts['assets']} |
| Asset copies skipped | {skip} |
| Asset SHA-256 mismatches | {len(asset_hash_mismatches)} |
| Missing matched-attachment files | {len(matched_attachment_missing)} |
| Broken curated knowledge links/anchors | {len(knowledge_link_failures)} |
| Missing HTML-index targets | {len(index_missing_targets)} |
| QA notebook code cells / errors / unexecuted | {len(notebook_code_cells)} / {len(notebook_errors)} / {len(notebook_unexecuted)} |
| Archive size before final checksum rewrite | {total_bytes / 1024 / 1024:.2f} MiB |

## Full-text search smoke tests

| Term | Matching message nodes |
| --- | ---: |
| project | {fts_counts['project']} |
| example | {fts_counts['example']} |
| 学习记录 | {fts_counts['学习记录']} |

## Scope caveat

Checks compare archive formats and file integrity. Manually review any extracted claims.
"""
    (archive / "VALIDATION_REPORT.md").write_text(report, encoding="utf-8", newline="\n")

    # Rewrite the checksum manifest after all curated and validation artifacts exist.
    paths = [path for path in archive.rglob("*") if path.is_file() and path != checksum_path and path.name != ".DS_Store"]
    with checksum_path.open("w", encoding="utf-8", newline="\n") as handle:
        for path in sorted(paths, key=lambda p: p.relative_to(archive).as_posix()):
            handle.write(f"{sha256_file(path)}  {path.relative_to(archive).as_posix()}\n")

    connection.close()
    print(json.dumps({
        "integrity": integrity,
        "database_counts": db_counts,
        "csv_counts": csv_counts,
        "canonical": canonical,
        "alternate": alternate,
        "fts_counts": fts_counts,
        "markdown": len(markdown_files),
        "html": len(html_files),
        "knowledge_link_failures": len(knowledge_link_failures),
        "asset_hash_mismatches": len(asset_hash_mismatches),
        "notebook_errors": len(notebook_errors),
        "archive_mib": round(total_bytes / 1024 / 1024, 2),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except OSError:
        raise SystemExit("File access failed. Check paths, permissions and available disk space.") from None
    except Exception:
        raise SystemExit("Archive verification failed. Keep the export and rebuild separately.") from None
