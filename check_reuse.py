"""Independent fixture. Run from any directory, without original user data."""
import argparse
import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote

HERE = Path(__file__).resolve().parent
BUILD = "build_chatgpt_archive.py"
NOTEBOOK = "make_archive_qa_notebook.py"
VERIFY = "final_validate_archive.py"
SEARCH = "search_history.py"
DATA = b"local test"
TEXT = "=1+2\n我需要整理天文观测\n```\n</script><img src='sample'>\n;const q="
ASSET_NAME = "CON.星图 (1)#%.txt"


def node(key, text, role="user", parent=None, metadata=None):
    return {"parent": parent, "message": {
        "id": key, "author": {"role": role}, "metadata": metadata or {},
        "content": {"parts": [text], "content_type": "text"},
    }}


def fixture():
    title = "天文观测" * 32 + ' [🚀] : * ? /'
    refs = [
        {"id": "star", "name": ASSET_NAME, "size": len(DATA)},
        {"name": "duplicate.txt", "size": 1},
        {"id": "lost", "name": "missing.png", "size": len(DATA)},
    ]
    return [{
        "conversation_id": "fixture-a", "title": title, "current_node": "selected",
        "create_time": 1700000000, "update_time": 1700000001,
        "mapping": {
            "start": {"message": None},
            "main": node("first", TEXT, parent="start", metadata={"attachments": refs}),
            "alternate": node("retried", "分支标识", "assistant", "main"),
            "selected": node("selected", "选中回答", "assistant", "main"),
        },
    }, {
        "id": "fixture-b", "title": title, "current_node": "new",
        "create_time": 1700000001, "update_time": 1700000002,
        "mapping": {"new": node("new", "only-here 新月 CAFe\u0301\x1b[0m")},
    }, {
        "id": "fixture-c", "title": "Empty" + "X"*380, "current_node": None, "mapping": {},
        "default_model_slug": "M"*280,
    }]


def check_web(page):
    # Optional. Run only the HTML scripts generated from this synthetic fixture.
    js = r"""
const assert = require("node:assert/strict");
const controls = Object.fromEntries(["#query","#topic","#sort","#results","#status"].map(id=>[
  id, {value:"",addEventListener(event, fn){this[event]=fn},insertAdjacentHTML(){}}
]));
const document = {querySelector: id => controls[id]};
const pageScripts = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const context = require("node:vm").createContext({document});
for (const script of pageScripts) require("node:vm").runInContext(script, context, {timeout: 2000});
function check(term, expected){
  controls["#query"].value = term;
  controls["#query"].input();
  assert.equal(controls["#status"].textContent, expected + " of 3 conversations");
  assert.equal((controls["#results"].innerHTML.match(/<article/g)||[]).length, expected);
}
check("",3);
check("天文",2);
check("ONLY-HERE",1);
check("分支标识",1);
check("unmatched",0);
assert.match(controls["#results"].innerHTML, /No conversations found/);
controls["#topic"].value = "Unknown topic";
controls["#topic"].change();
check("",0);
controls["#topic"].value = "";
controls["#topic"].change();
check("café",1);
check("",3);
function checkOrder(sort, ids) {
  controls["#sort"].value = sort;
  controls["#sort"].change();
  const hrefs = require("node:vm").runInContext("DATA.map(x => [x.id, x.href])",context);
  const lookup = new Map(hrefs);
  const html = controls["#results"].innerHTML;
  const positions = ids.map(id => html.indexOf(lookup.get(id)));
  assert(positions.every((p,i) => p >= 0 && (!i || p > positions[i-1])));
}
checkOrder("updated-desc",["fixture-b","fixture-a","fixture-c"]);
checkOrder("created-asc",["fixture-a","fixture-b","fixture-c"]);
checkOrder("created-desc",["fixture-b","fixture-a","fixture-c"]);
"""
    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert len(scripts) == 2
    node_bin = shutil.which("node")
    if not node_bin:
        raise SystemExit("Optional web check requires Node.js on PATH. Omit --with-node for the Python checks.")
    subprocess.run([node_bin, "-e", js], input=json.dumps(scripts).encode(), capture_output=True, check=True, timeout=15)
    print("PASS generated index JavaScript with simulated controls")


def check(tmp, with_node):
    def run(name, *args, failure=None, notice=None):
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(HERE / name), *map(str, args)],
                              cwd=tmp, capture_output=True, encoding="utf-8")
        assert "Traceback" not in proc.stderr and str(tmp) not in proc.stderr and str(HERE) not in proc.stderr
        if failure:
            assert proc.returncode and failure in proc.stderr, proc.stderr
            return proc.stderr
        else:
            assert proc.returncode == 0, proc.stderr
            assert str(tmp) not in proc.stdout
        if notice:
            assert notice in proc.stderr
        return proc.stdout

    src, out = tmp / "合成 输入", tmp / "独立 归档 #1"
    src.mkdir()
    records = fixture()
    # A missing reply timestamp is not evidence that the reply came first.
    records[0]["mapping"]["main"]["message"]["create_time"] = 1700000000
    body = src / "conversations.json"
    body.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8-sig")
    (src / "star.dat").write_bytes(DATA)
    (src / "a.dat").write_bytes(b"a")
    (src / "b.dat").write_bytes(b"b")
    names = {"star.dat": ASSET_NAME, "a.dat": "duplicate.txt", "b.dat": "duplicate.txt"}
    (src / "conversation_asset_file_names.json").write_text(json.dumps(names), encoding="utf-8-sig")
    before = {f.name: f.read_bytes() for f in src.iterdir()}
    run(BUILD, "--source", src, "--output", out)
    run(NOTEBOOK, out)
    run(NOTEBOOK, out)
    book = out / "reproducibility/archive_quality_checks.ipynb"
    pristine = book.read_bytes()
    edited = json.loads(pristine)
    edited["cells"][0]["source"] = ["Keep these notes"]
    book.write_text(json.dumps(edited), encoding="utf-8")
    modified = book.read_bytes()
    original_manifest = (out / "checksums.sha256").read_bytes()
    run(NOTEBOOK, out, failure="notebook missing or changed")
    run(VERIFY, out, failure="notebook verification failed")
    assert book.read_bytes() == modified
    assert (out / "checksums.sha256").read_bytes() == original_manifest
    book.write_bytes(pristine)
    run(VERIFY, out)
    run(VERIFY, out)
    assert before == {f.name: f.read_bytes() for f in src.iterdir()}
    info = json.loads((out / "BUILD_INFO.json").read_text(encoding="utf-8"))["quality"]
    assert info["conversation_count"] == 3 and info["message_node_count"] == 4
    assert info["canonical_message_count"] == 3 and info["alternate_message_count"] == 1
    assert info["attachment_match_status"] == {"matched": 1, "missing": 1, "ambiguous": 1}
    assert all(len(p.name.encode()) <= 255 for p in out.rglob("*"))
    html = (out / "html/index.html").read_text(encoding="utf-8")
    assert "<img" not in html and "default-src 'none'" in html
    assert 'role="status"' in html and html.count("aria-label=") == 3
    assert "minmax(0,1fr)" in html and "overflow-wrap:anywhere" in html
    assert "M"*280 in html and "X"*380 in html
    assert any("X"*380 in p.read_text(encoding="utf-8") and "body{overflow-wrap:anywhere}" in
               p.read_text(encoding="utf-8") for p in (out / "html/conversations").glob("*.html"))
    if with_node:
        check_web(html)
    db = sqlite3.connect((out / "chatgpt_history.sqlite").as_uri() + "?mode=ro", uri=True)
    assert db.execute("SELECT text FROM messages WHERE message_id='first'").fetchone()[0] == TEXT
    assert db.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH ?", ("only",)).fetchone()[0] == 1
    page, md = (out / rel for rel in db.execute(
        "SELECT html_path, markdown_path FROM conversations WHERE conversation_id='fixture-a'"
    ).fetchone())
    db.close()
    contents = page.read_text(encoding="utf-8")
    for text in (contents, md.read_text(encoding="utf-8")):
        assert text.index("我需要整理") < text.index("选中回答")
    found = run(SEARCH, "--archive", out, "café", "ONLY-HERE", "--full")
    assert "新月" in found and "\x1b" not in found
    run(SEARCH, "--archive", out, "title", "--limit", "-1", failure="positive search limit")
    run(SEARCH, "--archive", out, " ", failure="nonempty search terms")
    print("PASS Unicode search, branch order, terminal output and notebook edit protection")
    target, = re.findall('href="(.*?assets/[^"]*)"', contents)
    assert (page.parent / unquote(target)).read_bytes() == DATA
    with (out / "csv/messages.csv").open(encoding="utf-8-sig", newline="") as f:
        first, = [r for r in csv.DictReader(f) if r["message_id"] == "first"]
        assert first["text"] == "'" + TEXT
    assert "天文观测" in run(SEARCH, "--archive", out, "天文")
    assert not run(SEARCH, "--archive", out, "分支标识", notice="No matching messages")
    assert "分支标识" in run(SEARCH, "--archive", out, "分支标识", "--all-roles", "--all-branches")
    for path in out.rglob("*"):
        if path.is_file():
            assert tmp.name.encode() not in path.read_bytes()
            if os.name == "posix":
                assert not path.stat().st_mode & 0o077
    print("PASS BOM, long CJK names, 3 conversations, 4 messages, attachment states, privacy and source preservation")

    skipped = tmp / "skip"
    run(BUILD, "--source", src, "--output", skipped, "--skip-assets")
    run(NOTEBOOK, skipped)
    run(VERIFY, skipped)
    assert not list((skipped / "assets").iterdir())
    assert not any("assets/" in p.read_text(encoding="utf-8") for p in (skipped / "html").rglob("*.html"))
    run(BUILD, "--source", src, "--output", out, failure="empty output")
    run(BUILD, "--source", src, "--output", src / "result", failure="separate source")
    mixed = tmp / "mixed"
    mixed.mkdir()
    (mixed / "conversations.json").write_bytes(body.read_bytes())
    (mixed / "conversations-2.json").write_bytes(body.read_bytes())
    run(BUILD, "--source", mixed, "--output", tmp / "rejected", failure="Separate single-file")
    if os.name == "posix":
        linked = tmp / "linked"
        linked.mkdir()
        (linked / "conversations.json").symlink_to(body)
        run(BUILD, "--source", linked, "--output", tmp / "rejected", failure="symbolic links")
    repeated_key = tmp / "duplicate-key"
    repeated_key.mkdir()
    (repeated_key / "conversations.json").write_text(
        '[{"id":"synthetic","mapping":{"first":{}},"mapping":{}}]', encoding="utf-8")
    run(BUILD, "--source", repeated_key, "--output", tmp / "rejected", failure="Duplicate JSON key")
    run(BUILD, "--source", src, "--output", tmp / "rejected", "--timezone", "invalid/Zone",
        failure="Unknown time zone")
    duplicate = tmp / "duplicate"
    duplicate.mkdir()
    records[1]["mapping"]["new"]["message"]["id"] = "first"
    (duplicate / "conversations.json").write_text(json.dumps(records), encoding="utf-8")
    run(BUILD, "--source", duplicate, "--output", tmp / "rejected", failure="Duplicate message")
    assert not (tmp / "rejected").exists()
    # Locate the offending record across split exports. Never print its contents.
    split = tmp / "split"
    split.mkdir()
    (split / "conversations-1.json").write_text('[{"id":"a","mapping":{}}]', encoding="utf-8")
    shard = split / "conversations-2.json"
    for invalid, detail in (
        ('null', "conversation object"),
        ('{"id":"private-marker","mapping":{', "Invalid JSON"),
        ('{"id":"private-marker","mapping":{},"mapping":{}}', "Duplicate JSON key"),
        ('{"id":"a","mapping":{}}', "Duplicate conversation"),
        ('{"id":"private-marker","mapping":[]}', "mapping object"),
        ('{"id":"private-marker","mapping":{},"title":"\\ud800"}', "UTF-8"),
        ('{"id":"private-marker","mapping":{"n":false}}', "node IDs"),
        ('{"id":"private-marker","mapping":{"n":{"message":{}}}}', "message object"),
        ('{"id":"private-marker","mapping":{"n":{"message":{"content":{"parts":0}}}}}', "content.parts"),
        ('{"id":"private-marker","mapping":{"n":{"message":{"metadata":{"attachments":"oops"}}}}}', "attachments"),
        ('{"id":"private-marker","mapping":{},"create_time":"invalid"}', "timestamp"),
    ):
        shard.write_text('[{"id":"b","mapping":{}},' + invalid + ']', encoding="utf-8")
        error = run(BUILD, "--source", split, "--output", tmp / "rejected", failure=detail)
        assert "conversations-2.json, record 2" in error and "private-marker" not in error
        assert not (tmp / "rejected").exists()

    missing = tmp / "private-marker"
    run(BUILD, "--source", missing, "--output", tmp / "rejected", failure="unpacked export")
    for script in (NOTEBOOK, VERIFY):
        run(script, missing, failure="existing archive directory")
    run(SEARCH, "term", "--archive", missing, failure="existing archive database")
    run("query_kb_candidates.py", "--archive", missing, failure="existing archive database")
    for script in (BUILD, NOTEBOOK, VERIFY, SEARCH, "query_kb_candidates.py", "check.py", "check_reuse.py"):
        run(script, "--unknown", missing, failure="--help")

    demo = tmp / "demo"
    assert "Demo verified" in run("check.py", "--demo", demo)
    assert "star chart" in run(SEARCH, "star chart", "--archive", demo)
    run("check.py", "--demo", demo, failure="new demo folder")
    run(VERIFY, demo)
    manifest = (out / "checksums.sha256").read_bytes()
    page.write_text(contents + "changed", encoding="utf-8")
    run(VERIFY, out, failure="checksum mismatch")
    assert manifest == (out / "checksums.sha256").read_bytes()
    print("PASS skip-assets, input/output boundary checks and change detection")


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unknown arguments, including private paths.
        self.exit(2, "Invalid command arguments. See --help for usage.\n")


def main():
    if not __debug__:
        raise SystemExit("Run without Python optimization")
    parser = PrivateParser()
    parser.add_argument("--with-node", action="store_true", help="also exercise the generated web index using local Node.js")
    args = parser.parse_args()
    with TemporaryDirectory() as root:
        check(Path(root).resolve(), args.with_node)


if __name__ == "__main__":
    try:
        main()
    except OSError:
        raise SystemExit("File access failed. Check paths, permissions and available disk space.") from None
    except Exception:
        raise SystemExit("Synthetic reuse checks failed. Check Python and, if requested, Node.js.") from None
