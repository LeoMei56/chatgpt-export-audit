"""End-to-end checks with temporary synthetic inputs only."""
from pathlib import Path
import argparse
import json
import subprocess
import sys
import sqlite3
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent


def run(tmp, name, *args, error=False):
    proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(HERE / name), *map(str, args)],
                          cwd=tmp, capture_output=True, encoding="utf-8")
    if (proc.returncode != 0) != error:
        raise SystemExit(name + " failed. Check Python, SQLite FTS5 and writable directories.")
    return proc.stderr if error else proc.stdout


if not __debug__:
    raise SystemExit("Run checks without Python optimization")


def sample(i):
    def node(key, role, text, parent, children):
        return {"id":key,"parent":parent,"children":children,
                "message":{"id":key,"author":{"role":role},"content":{"content_type":"text","parts":[text]},
                           "create_time":1700000000,"metadata":{},"status":"finished_successfully","weight":1,"recipient":"all"}}
    return {"id":"fictional-"+i,"title":"Example","create_time":1700000000,"update_time":1700000001,
            "current_node":"b"+i,"mapping":{
                "a"+i:node("a"+i,"user","I prefer project example 学习记录",None,["b"+i,"c"+i]),
                "b"+i:node("b"+i,"assistant","first response","a"+i,[]),
                "c"+i:node("c"+i,"assistant","alternate","a"+i,[])}}

def demo(tmp, destination):
    output = destination.resolve()
    if destination.is_symlink() or output.exists() or output == HERE or HERE in output.parents:
        raise SystemExit("Choose a new demo folder outside the project.")
    samples = [
        ("Learning the night sky", "I want to learn to read a star chart. Where should I start?",
         "Begin with one familiar constellation. Mark its position on the chart.",
         "Start with the brightest star and trace a nearby pattern."),
        ("月相观察笔记", "我准备做一个月相观察项目，应该记录什么？",
         "每次记录日期、时间、天气和月亮的形状。", "试试在表格中增加一列手绘草图。"),
        ("A Python notebook", "I prefer to keep a Python log of my telescope sessions.",
         "Save one row per observation with the date and notes.",
         "You could keep one short text file per session."),
    ]
    records = []
    for i, (title, *parts) in enumerate(samples, 1):
        record = sample(str(i))
        start = 1700000000 + i * 86400
        record.update(title=title, create_time=start, update_time=start+2, default_model_slug="demo")
        for j, (node, text) in enumerate(zip(record["mapping"].values(), parts, strict=True)):
            node["message"]["content"]["parts"] = [text]
            node["message"]["create_time"] = start+j
        records.append(record)
    source = tmp / "synthetic"
    source.mkdir()
    (source / "conversations.json").write_text(json.dumps(records), encoding="utf-8")
    run(tmp, "build_chatgpt_archive.py", "--source", source, "--output", output)
    run(tmp, "make_archive_qa_notebook.py", output)
    run(tmp, "final_validate_archive.py", output)
    print('Demo verified. Open html/index.html in the demo folder and search for "star chart".')


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unknown arguments, including private paths.
        self.exit(2, "Invalid command arguments. See --help for usage.\n")


def main():
    parser = PrivateParser(description="Run synthetic checks or create a persistent offline demo.")
    parser.add_argument("--demo", type=Path, metavar="NEW_FOLDER", help="create a synthetic archive outside the project")
    args = parser.parse_args()
    with TemporaryDirectory() as folder:
        tmp = Path(folder)
        if args.demo is not None:
            demo(tmp, args.demo)
            raise SystemExit(0)
        for mode in ("single", "split", "skip"):
            source = tmp / mode
            source.mkdir()
            if mode=="single":
                (source/"conversations.json").write_text(json.dumps([sample("1"),sample("2")]),encoding="utf-8")
            else:
                for i in ["1","2"]:
                    (source/f"conversations-{i}.json").write_text(json.dumps([sample(i)]),encoding="utf-8")
            (source/"sample.dat").write_bytes(b"synthetic content")
            out = tmp / ("archive-"+mode)
            run(tmp, "build_chatgpt_archive.py","--source",source,"--output",out,*(["--skip-assets"] if mode=="skip" else []))
            db = sqlite3.connect((out/"chatgpt_history.sqlite").as_uri()+"?mode=ro",uri=True)
            assert db.execute("SELECT COUNT(*), SUM(is_canonical) FROM messages").fetchone()==(6,4)
            assert db.execute("PRAGMA integrity_check").fetchone()==("ok",)
            db.close()
            assert "学习记录" in run(tmp, "search_history.py","example","--archive",out)
            assert "CANDIDATES" in run(tmp, "query_kb_candidates.py","--archive",out)
            run(tmp, "make_archive_qa_notebook.py",out)
            run(tmp, "final_validate_archive.py",out)
            assert (out/"VALIDATION_REPORT.md").exists()
            assert len(list((out/"html/conversations").glob("*.html")))==2
            assert "empty output" in run(tmp, "build_chatgpt_archive.py","--source",source,"--output",out,error=True)
            print("PASS",mode,"2 conversations, 6 messages including 2 alternate nodes")


if __name__ == "__main__":
    try:
        main()
    except OSError:
        raise SystemExit("File access failed. Check paths, permissions and available disk space.") from None
    except Exception:
        raise SystemExit("Synthetic checks failed. Check your Python installation and SQLite FTS5 support.") from None
