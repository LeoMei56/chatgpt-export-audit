import argparse
import sqlite3
import sys
from pathlib import Path


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unknown arguments, including private paths.
        self.exit(2, "Invalid command arguments. See --help for usage.\n")


def main():
    parser = PrivateParser(description="List archive topics and rule-based knowledge candidates")
    parser.add_argument("--archive", type=Path, default=Path("outputs/chatgpt-history-archive"))
    args = parser.parse_args()
    db = args.archive / "chatgpt_history.sqlite"
    if not db.is_file():
        raise SystemExit("Expected an existing archive database. Check --archive.")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    connection = sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True)

    print("TOPICS")
    for row in connection.execute(
        "SELECT topic, COUNT(DISTINCT conversation_id), SUM(score) "
        "FROM conversation_topics GROUP BY topic ORDER BY SUM(score) DESC"
    ):
        print(row)

    print("\nCANDIDATES")
    for row in connection.execute(
        "SELECT candidate_type, COUNT(*) FROM knowledge_candidates "
        "GROUP BY candidate_type ORDER BY candidate_type"
    ):
        print(row)

    print("\nTOP CONVERSATIONS")
    for row in connection.execute(
        "SELECT create_iso, title, message_count_all, user_message_count "
        "FROM conversations ORDER BY message_count_all DESC LIMIT 20"
    ):
        print(row)

    for candidate_type in ("background", "experience_evidence", "preference", "goal", "constraint", "decision"):
        print(f"\n{candidate_type.upper()}")
        for row in connection.execute(
            "SELECT create_iso, title, score, replace(replace(excerpt, char(10), ' '), char(13), ' '), "
            "conversation_id, message_id FROM knowledge_candidates "
            "WHERE candidate_type=? ORDER BY score DESC, create_iso DESC LIMIT 35",
            (candidate_type,),
        ):
            print(row)

    connection.close()


if __name__ == "__main__":
    try:
        main()
    except OSError:
        raise SystemExit("File access failed. Check paths, permissions and available disk space.") from None
    except Exception:
        raise SystemExit("Query failed. Verify your archive with final_validate_archive.py.") from None
