import argparse
import sqlite3
import sys
import unicodedata
from pathlib import Path
from urllib.parse import quote


def search_key(value):
    return unicodedata.normalize("NFC", value).casefold()


def for_terminal(value):
    # Keep line breaks in --full, but never replay terminal escape sequences.
    return "".join(
        c if c in "\n\t" or unicodedata.category(c) != "Cc" else " "
        for c in value
    )


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unknown arguments, including private paths.
        self.exit(2, "Invalid command arguments. See --help for usage.\n")


def main():
    parser = PrivateParser(description="Find literal terms in archived messages")
    parser.add_argument("terms", nargs="+")
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--all-roles", action="store_true")
    parser.add_argument("--all-branches", action="store_true")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--archive", type=Path, default=Path("outputs/chatgpt-history-archive"))
    args = parser.parse_args()
    if not 1 <= args.limit <= 2**63 - 1:
        parser.exit(2, "Use a positive search limit\n")
    if any(not term.strip() for term in args.terms):
        parser.exit(2, "Supply nonempty search terms\n")
    db = args.archive / "chatgpt_history.sqlite"

    if not db.is_file():
        raise SystemExit("Expected an existing archive database. Check --archive.")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    connection = sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True)

    # Stock SQLite lower() only handles ASCII.
    connection.create_function("search_key", 1, search_key, deterministic=True)
    where = []
    params = []
    for term in args.terms:
        where.append("instr(search_key(m.text), ?) > 0")
        params.append(search_key(term))
    if not args.all_roles:
        where.append("m.role='user'")
    if not args.all_branches:
        where.append("m.is_canonical=1")
    params.append(args.limit)

    sql = f"""
    SELECT m.create_iso, c.title, m.message_id, c.markdown_path, m.text
    FROM messages m JOIN conversations c USING (conversation_id)
    WHERE {' AND '.join(where)}
    ORDER BY m.create_time DESC
    LIMIT ?
    """
    found = False
    for create_iso, title, message_id, markdown_path, text in connection.execute(sql, params):
        found = True
        shown = text if args.full else " ".join(text.split())[:700]
        anchor = quote(message_id, safe="")
        print(for_terminal(
            f"DATE: {create_iso}\nTITLE: {title}\nMESSAGE: {message_id}\n"
            f"PATH: {markdown_path}#msg-{anchor}\nTEXT: {shown}\n---"
        ))

    connection.close()
    if not found:
        print("No matching messages. Try another term or use --all-branches --all-roles.", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except OSError:
        raise SystemExit("File access failed. Check paths, permissions and available disk space.") from None
    except Exception:
        raise SystemExit("Search failed. Verify your archive with final_validate_archive.py.") from None
