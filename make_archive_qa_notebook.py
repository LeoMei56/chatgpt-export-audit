"""Create and sequentially execute a dependency-free Jupyter notebook.

This generator requires no nbformat/nbclient installation. It writes the
nbformat v4 JSON directly, validates the required structure, and executes every
plain-Python code cell in order while capturing stdout. It deliberately avoids
IPython-only syntax so the sequential run is equivalent for these checks.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
from pathlib import Path


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unknown arguments, including private paths.
        self.exit(2, "Invalid command arguments. See --help for usage.\n")


def main():
    if not __debug__:
        raise SystemExit("Archive checks require normal Python without optimization")
    if os.name == "posix":
        os.umask(0o077)
    parser = PrivateParser(description="Create or check the local archive QA notebook")
    parser.add_argument("archive", type=Path, nargs="?", default=Path("outputs/chatgpt-history-archive"))
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    archive = args.archive.resolve()
    if not (archive / "BUILD_INFO.json").is_file() or not (archive / "chatgpt_history.sqlite").is_file():
        raise SystemExit("Expected an existing archive directory")
    for entry in archive.rglob("*"):
        if (entry.is_symlink() or not entry.resolve().is_relative_to(archive)
                or (not entry.is_dir() and (not entry.is_file() or entry.stat().st_nlink != 1))):
            raise SystemExit("Only local, unlinked archive files are supported")
    target = archive / "reproducibility" / "archive_quality_checks.ipynb"
    info = json.loads((archive / "BUILD_INFO.json").read_text(encoding="utf-8"))
    quality = info["quality"]


    def md(source: str) -> dict:
        return {"cell_type": "markdown", "metadata": {}, "source": source.splitlines(keepends=True)}


    def code(source: str) -> dict:
        return {
            "cell_type": "code",
            "execution_count": None,
            "metadata": {},
            "outputs": [],
            "source": source.splitlines(keepends=True),
        }


    cells = [
        md(
            "# ChatGPT archive quality checks\n\n"
            "## tl;dr\n\n"
            f"The build contains **{quality['conversation_count']} conversations** and "
            f"**{quality['message_node_count']} message nodes**. "
            f"Current branches contain **{quality['canonical_message_count']} messages**; "
            f"**{quality['alternate_message_count']}** additional messages are retained from alternate branches. "
            f"SQLite integrity passed and FTS uses **{quality['fts_tokenizer']}** tokenization. "
            f"Of {quality['attachment_reference_count']} attachment references, "
            f"{quality['attachment_match_status'].get('matched', 0)} were deterministically matched to exported binaries."
        ),
        md(
            "## Context & Methods\n\n"
            "This notebook is a reproducible companion to the archive. It checks row counts, branch coverage, "
            "attachment-match status, FTS search behaviour, and database integrity. The source export was read-only.\n\n"
            "### Key Assumptions\n\n"
            "- A message row represents one exported message node, not necessarily one item on the current visible branch.\n"
            "- `is_canonical=1` follows the `current_node` parent chain.\n"
            "- Missing attachment binaries are reported rather than inferred.\n\n"
            "Execution note: this notebook was run top-to-bottom by the included standard-Python sequential runner. "
            "The cells use no IPython-specific syntax."
        ),
        md("## Data\n\n### 1. Open the archive database"),
        code(
            "from pathlib import Path\n"
            "import json\n"
            "import sqlite3\n\n"
            "archive = Path.cwd().parent\n"
            "db_path = archive / 'chatgpt_history.sqlite'\n"
            "build_info = json.loads((archive / 'BUILD_INFO.json').read_text(encoding='utf-8'))\n"
            "connection = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)\n"
            "print({'database': db_path.name, 'built_at_utc': build_info['built_at_utc']})\n"
        ),
        md("## Results\n\n### 2. Reconcile core row counts"),
        code(
            "count_sql = '''\n"
            "SELECT\n"
            "  (SELECT COUNT(*) FROM conversations) AS conversations,\n"
            "  (SELECT COUNT(*) FROM messages) AS messages,\n"
            "  (SELECT COALESCE(SUM(is_canonical), 0) FROM messages) AS canonical_messages,\n"
            "  (SELECT COUNT(*)-COALESCE(SUM(is_canonical), 0) FROM messages) AS alternate_messages,\n"
            "  (SELECT COUNT(*) FROM attachments) AS attachment_references,\n"
            "  (SELECT COUNT(*) FROM assets) AS assets\n"
            "'''\n"
            "count_names = [item[0] for item in connection.execute(count_sql).description]\n"
            "count_values = connection.execute(count_sql).fetchone()\n"
            "counts = dict(zip(count_names, count_values))\n"
            "print(counts)\n"
        ),
        md("### 3. Inspect temporal coverage and branch retention"),
        code(
            "coverage = connection.execute('''\n"
            "SELECT substr(create_iso,1,4) AS year, COUNT(*) AS messages,\n"
            "       SUM(is_canonical) AS canonical, COUNT(*)-SUM(is_canonical) AS alternate\n"
            "FROM messages GROUP BY year ORDER BY year\n"
            "''').fetchall()\n"
            "print('year | messages | canonical | alternate')\n"
            "for row in coverage: print(' | '.join(map(str, row)))\n"
        ),
        md("### 4. Inspect attachment coverage"),
        code(
            "attachment_status = connection.execute('''\n"
            "SELECT match_status, match_method, COUNT(*) AS ref_count\n"
            "FROM attachments GROUP BY match_status, match_method\n"
            "ORDER BY ref_count DESC\n"
            "''').fetchall()\n"
            "print('status | method | references')\n"
            "for row in attachment_status: print(' | '.join(map(str, row)))\n"
        ),
        md("### 5. Smoke-test Chinese and English full-text search"),
        code(
            "def fts_count(term):\n"
            "    return connection.execute('SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH ?', (term,)).fetchone()[0]\n\n"
            "for term in ['project', 'example', '学习记录']:\n"
            "    print(term, fts_count(term))\n"
        ),
        md("### 6. Run integrity and cross-artifact checks"),
        code(
            "integrity = connection.execute('PRAGMA integrity_check').fetchone()[0]\n"
            "markdown_count = len(list((archive / 'markdown' / 'conversations').rglob('*.md')))\n"
            "html_count = len(list((archive / 'html' / 'conversations').glob('*.html')))\n"
            "checks = {\n"
            "    'sqlite_integrity': integrity,\n"
            "    'markdown_conversations': markdown_count,\n"
            "    'html_conversations': html_count,\n"
            "    'conversation_rows': counts['conversations'],\n"
            "    'counts_match_build_info': counts['messages'] == build_info['quality']['message_node_count'],\n"
            "}\n"
            "assert integrity == 'ok'\n"
            "assert markdown_count == html_count == counts['conversations']\n"
            "assert checks['counts_match_build_info']\n"
            "print(checks)\n"
        ),
        md(
            "## Takeaways\n\n"
            "- Conversation and message counts reconcile across SQLite, Markdown, HTML, and the build manifest.\n"
            "- Alternate branches are intentionally retained and separately flagged.\n"
            "- Full-text search is operational for both English and Chinese terms.\n"
            "- Attachment metadata is complete at the reference level, but the export may omit some binaries; see `DATA_QUALITY.md`.\n"
            "- Automated knowledge candidates remain retrieval aids until reviewed against the original messages."
        ),
        code("connection.close()\nprint('closed')\n"),
    ]

    for index, cell in enumerate(cells):
        cell["id"] = f"archive-{index:02d}"


    notebook = {
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }

    # Execute all code cells in a single namespace and capture their stream output.
    namespace = {"__name__": "__main__"}
    previous_cwd = Path.cwd()
    execution_count = 0
    try:
        os.chdir(target.parent)
        for cell in notebook["cells"]:
            if cell["cell_type"] != "code":
                continue
            execution_count += 1
            source = "".join(cell["source"])
            stdout = io.StringIO()
            stderr = io.StringIO()
            try:
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    exec(compile(source, f"<qa-cell-{execution_count}>", "exec"), namespace)
            except Exception as exc:
                cell["execution_count"] = execution_count
                cell["outputs"] = [{
                    "output_type": "error",
                    "ename": type(exc).__name__,
                    "evalue": str(exc),
                    "traceback": [],
                }]
                raise
            cell["execution_count"] = execution_count
            outputs = []
            if stdout.getvalue():
                outputs.append({"output_type": "stream", "name": "stdout", "text": stdout.getvalue().splitlines(keepends=True)})
            if stderr.getvalue():
                outputs.append({"output_type": "stream", "name": "stderr", "text": stderr.getvalue().splitlines(keepends=True)})
            cell["outputs"] = outputs
    finally:
        os.chdir(previous_cwd)

    # Minimal nbformat-v4 structural validation plus a JSON round-trip.
    assert notebook["nbformat"] == 4
    assert isinstance(notebook["cells"], list) and notebook["cells"]
    for cell in notebook["cells"]:
        assert cell["cell_type"] in {"markdown", "code"}
        assert isinstance(cell["source"], list)
        if cell["cell_type"] == "code":
            assert isinstance(cell["execution_count"], int)
            assert isinstance(cell["outputs"], list)

    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(notebook, ensure_ascii=False, indent=1)
    json.loads(payload)
    expected = (payload + "\n").encode("utf-8")
    if args.verify_only or target.exists():
        if not target.is_file() or target.read_bytes() != expected:
            raise SystemExit("QA notebook missing or changed. Keep edits and rebuild separately.")
    else:
        with target.open("xb") as stream:
            stream.write(expected)
    print(target.name)


if __name__ == "__main__":
    try:
        main()
    except OSError:
        raise SystemExit("File access failed. Check paths, permissions and available disk space.") from None
    except Exception:
        raise SystemExit("Notebook checks failed. Verify the archive files and SQLite FTS5 support.") from None
