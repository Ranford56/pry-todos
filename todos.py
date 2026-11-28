#!/usr/bin/env python3
"""PRYs to-do index. MEMORY.md files (source of truth) -> SQLite cache -> web app.

  todos.py sync    scan all MEMORY.md into todos.db (also creates missing ones)
  todos.py init    create missing MEMORY.md stubs only
  todos.py hook    Claude Code Stop hook: auto() if the session ran inside ~/PRYs
  todos.py serve   local web app with direct edits (TODOS_HOST, TODOS_PORT, TODOS_TOKEN)
  todos.py publish pull edits queued from the GitHub Pages site, apply them, push todos.json
                   to the private data repo (TODOS_DATA_REMOTE; cloned into .data/ on first use)
  todos.py auto    publish if .data/ exists, else sync (what the timer and the hook run)
"""
import hashlib, hmac, json, os, re, sqlite3, subprocess, sys, time
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(os.environ.get("PRYS_ROOT", Path.home() / "PRYs")).resolve()
HERE = Path(__file__).resolve().parent
DB = Path(os.environ.get("TODOS_DB", HERE / "todos.db"))
DATA = Path(os.environ.get("TODOS_DATA", HERE / ".data"))
REMOTE = os.environ.get("TODOS_DATA_REMOTE", "git@github.com:Ranford56/pry-todos-data.git")
SKIP = {"node_modules", ".git", ".venv", "venv", "dist", "build", "__pycache__", ".claude"}
LISTS = ("inbox", "next", "waiting", "someday")
STATUS = {" ": "pending", "~": "doing", "x": "done"}
MARK = {v: k for k, v in STATUS.items()}
TITLE_LIMIT = 50
LINE = re.compile(r"^- \[([ ~xX])\] (.*)$")
TAIL = re.compile(r"(?:\s+#(next|waiting|someday))?(?:\s+✓(\d{4}-\d{2}-\d{2}))?\s*$")
STUB = "# MEMORY.md\n<!-- Gitignored. Maintained by Claude; rules in ~/PRYs/CLAUDE.md -->\n\n## Pending\n\n## Done\n"


def render(mark, text, lst, done):
    return f"- [{mark}] {text}" + (f" #{lst}" if lst != "inbox" else "") + (f" ✓{done}" if done else "")


def render_description(description):
    return f"  Description: {description}"


DUE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def detail_lines(lines, n):
    """Indented lines right under task line n: (description, due, how many lines they take)."""
    description, due, k = "", "", n + 1
    while k < len(lines) and lines[k].startswith(("  Description: ", "  Vence: ")):
        if lines[k].startswith("  Description: "):
            description = lines[k].removeprefix("  Description: ").strip()
        else:
            due = lines[k].removeprefix("  Vence: ").strip()
        k += 1
    return description, due, k - n - 1


def parse(line):
    m = LINE.match(line)
    if not m:
        return None
    body = m.group(2)
    t = TAIL.search(body)
    return STATUS[m.group(1).lower()], body[: t.start()], t.group(1) or "inbox", t.group(2)


def project_metadata(path, name):
    lines = Path(path).read_text().splitlines()
    metadata = {"name": name, "title": name, "description": "", "tags": []}
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == "## Project")
    except StopIteration:
        return metadata
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        if line.startswith("- Name: "):
            metadata["title"] = line.removeprefix("- Name: ").strip() or name
        elif line.startswith("- Description: "):
            metadata["description"] = line.removeprefix("- Description: ").strip()
        elif line.startswith("- Tags: "):
            metadata["tags"] = [tag.strip() for tag in line.removeprefix("- Tags: ").split(",") if tag.strip()]
    return metadata


def empty_project_context():
    return {"active": False, "focus": "", "why": "", "next": "", "updated": "", "decisions": []}


def project_context(path):
    lines = Path(path).read_text().splitlines()
    context = empty_project_context()
    start = next((i for i, line in enumerate(lines) if line.strip() == "## Context"), None)
    if start is None:
        return context
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    for line in lines[start + 1:end]:
        if line.startswith("- Active: "):
            context["active"] = line.removeprefix("- Active: ").strip().lower() in ("yes", "true")
        elif line.startswith("- Focus: "):
            context["focus"] = line.removeprefix("- Focus: ").strip()
        elif line.startswith("- Why: "):
            context["why"] = line.removeprefix("- Why: ").strip()
        elif line.startswith("- Next: "):
            context["next"] = line.removeprefix("- Next: ").strip()
        elif line.startswith("- Updated: "):
            context["updated"] = line.removeprefix("- Updated: ").strip()
        elif line.startswith("- Decision: "):
            entry = line.removeprefix("- Decision: ")
            at, separator, text = entry.partition(" | ")
            if separator and text:
                context["decisions"].append({"at": at, "text": text})
    context["decisions"] = context["decisions"][-20:]
    return context


def update_project_context(path, payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("active"), bool):
        raise ValueError("active must be a boolean")
    values = {}
    for key, limit in (("focus", 500), ("why", 2000), ("next", 500), ("decision", 1000)):
        value = payload.get(key, "")
        if not isinstance(value, str):
            raise ValueError(f"{key} must be text")
        value = " ".join(value.split())
        if len(value) > limit:
            raise ValueError(f"{key} must be at most {limit} characters")
        values[key] = value

    previous = project_context(path)
    updated = datetime.now().astimezone().isoformat(timespec="minutes")
    decisions = previous["decisions"]
    if values["decision"]:
        decisions = decisions + [{"at": updated, "text": values["decision"]}]
    context = {
        "active": payload["active"],
        "focus": values["focus"],
        "why": values["why"],
        "next": values["next"],
        "updated": updated,
        "decisions": decisions[-20:],
    }
    block = [
        "## Context",
        f"- Active: {'yes' if context['active'] else 'no'}",
        f"- Focus: {context['focus']}",
        f"- Why: {context['why']}",
        f"- Next: {context['next']}",
        f"- Updated: {context['updated']}",
        *(f"- Decision: {item['at']} | {item['text']}" for item in context["decisions"]),
    ]

    lines = Path(path).read_text().splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == "## Context"), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        lines[start:end] = block + ([""] if end < len(lines) else [])
    else:
        project = next((i for i, line in enumerate(lines) if line.strip() == "## Project"), None)
        if project is not None:
            insert = next((i for i in range(project + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        else:
            insert = next((i for i, line in enumerate(lines) if line.strip() in ("## Pending", "## Done")), len(lines))
        lines[insert:insert] = block + ([""] if insert < len(lines) else [])
    Path(path).write_text("\n".join(lines) + "\n")


def normalize_tags(tags):
    if isinstance(tags, str):
        tags = tags.split(",")
    if not isinstance(tags, list):
        raise ValueError("tags must be a list")
    result, seen = [], set()
    for tag in tags:
        tag = " ".join(str(tag).split())[:40]
        key = tag.casefold()
        if tag and key not in seen:
            result.append(tag)
            seen.add(key)
    if len(result) > 12:
        raise ValueError("a project can have at most 12 tags")
    return result


def update_project_metadata(path, title, description, tags):
    if not isinstance(title, str) or not isinstance(description, str):
        raise ValueError("project name and description must be text")
    title = " ".join(title.split())[:100]
    description = " ".join(description.split())[:2000]
    if not title:
        raise ValueError("project name is required")
    tags = normalize_tags(tags)
    lines = Path(path).read_text().splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip() == "## Project"), None)
    block = ["## Project", f"- Name: {title}", f"- Description: {description}", f"- Tags: {', '.join(tags)}"]
    if start is None:
        i = next((i for i, line in enumerate(lines) if line.strip() == "## Pending"), len(lines))
        lines[i:i] = block + [""]
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        lines[start:end] = block + ([""] if end < len(lines) else [])
    Path(path).write_text("\n".join(lines) + "\n")


def project_of(f):
    return "PRYs" if f.parent == ROOT else str(f.parent.relative_to(ROOT))


def walk():
    for d, dirs, names in os.walk(ROOT):
        dirs[:] = sorted(x for x in dirs if x not in SKIP)
        if "MEMORY.md" in names:
            yield Path(d) / "MEMORY.md"


def init():
    """MEMORY.md in every top-level folder and every git repo (any depth). Never overwrites."""
    dirs = {ROOT} | {p for p in ROOT.iterdir() if p.is_dir() and not p.name.startswith(".")}
    for d, subs, names in os.walk(ROOT):
        if ".git" in subs or ".git" in names:  # dir, or file for submodules/worktrees
            dirs.add(Path(d))
        subs[:] = [x for x in subs if x not in SKIP]
    for d in dirs:
        f = d / "MEMORY.md"
        if not f.exists():
            f.write_text(STUB)
        elif not any(LINE.match(x) or x.strip() == "## Pending" for x in f.read_text().splitlines()):
            f.write_text(f.read_text().rstrip("\n") + "\n\n## Pending\n\n## Done\n")  # e.g. pre-existing prose file


def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.executescript(
        "create table if not exists project(name text primary key, path text);"
        "create table if not exists task(id text primary key, project text, path text, line int,"
        " status text, list text, text text, done text);"
    )
    for table, columns in (
        ("project", {"title": "text", "description": "text", "tags": "text", "context": "text"}),
        ("task", {"description": "text", "due": "text"}),
    ):
        existing = {row["name"] for row in con.execute(f"pragma table_info({table})")}
        for column, kind in columns.items():
            if column not in existing:
                con.execute(f"alter table {table} add column {column} {kind}")
    return con


def sync():
    init()
    projects, tasks = [], []
    for f in walk():
        name, seen = project_of(f), {}
        meta = project_metadata(f, name)
        context = project_context(f)
        projects.append((name, str(f), meta["title"], meta["description"],
                         json.dumps(meta["tags"], ensure_ascii=False),
                         json.dumps(context, ensure_ascii=False)))
        lines = f.read_text().splitlines()
        for n, line in enumerate(lines):
            p = parse(line)
            if p:
                k = seen[p[1]] = seen.get(p[1], 0) + 1  # same text twice in one file -> distinct ids
                tid = hashlib.sha1(f"{name}\0{p[1]}\0{k}".encode()).hexdigest()[:10]
                desc, due, _ = detail_lines(lines, n)
                tasks.append((tid, name, str(f), n, p[0], p[2], p[1], p[3], desc, due if DUE.match(due) else ""))
    with db() as con:
        con.execute("delete from project"); con.execute("delete from task")
        con.executemany(
            "insert into project (name,path,title,description,tags,context) values (?,?,?,?,?,?)", projects)
        con.executemany(
            "insert into task (id,project,path,line,status,list,text,done,description,due)"
            " values (?,?,?,?,?,?,?,?,?,?)", tasks)


def state():
    with db() as con:
        return {
            "projects": [
                {"name": r["name"], "title": r["title"] or r["name"],
                 "description": r["description"] or "", "tags": json.loads(r["tags"] or "[]"),
                 "context": json.loads(r["context"] or "{}") or empty_project_context()}
                for r in con.execute("select name,title,description,tags,context from project order by name")
            ],
            "tasks": [dict(r) for r in con.execute(
                "select id, project, status, list, text, done, description, coalesce(due, '') due from task"
                " order by status = 'doing' desc, project, line")],
            "synced": DB.stat().st_mtime,
        }


def _rewrite(path, fn):
    p = Path(path)
    lines = p.read_text().splitlines()
    fn(lines)
    tmp = p.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.replace(p)


def _update_task_lines(lines, line, mark, text, lst, done, description, due=""):
    taken = detail_lines(lines, line)[2]
    lines[line:line + 1 + taken] = [render(mark, text, lst, done)] + (
        [render_description(description)] if description else []) + ([f"  Vence: {due}"] if due else [])


def edit(tid, status=None, lst=None, text=None, description=None, due=None):
    sync()  # line numbers are only trusted right after a scan
    with db() as con:
        r = con.execute("select * from task where id = ?", (tid,)).fetchone()
    if not r:
        raise KeyError(tid)
    status, lst = status or r["status"], lst or r["list"]
    if text is not None and not isinstance(text, str):
        raise ValueError("title must be text")
    if description is not None and not isinstance(description, str):
        raise ValueError("description must be text")
    title_changed = text is not None
    text = " ".join((text if title_changed else r["text"]).split())
    description = " ".join((description if description is not None else r["description"] or "").split())
    if not text or (title_changed and text != r["text"] and len(text) > TITLE_LIMIT):
        raise ValueError(f"title must be between 1 and {TITLE_LIMIT} characters")
    if len(description) > 2000:
        raise ValueError("description must be at most 2000 characters")
    if status not in MARK or lst not in LISTS:
        raise ValueError("bad status/list")
    due = (r["due"] or "") if due is None else due.strip() if isinstance(due, str) else None
    if due is None or (due and not DUE.match(due)):
        raise ValueError("due must be YYYY-MM-DD or empty")
    done = (r["done"] or date.today().isoformat()) if status == "done" else None
    _rewrite(r["path"], lambda L: _update_task_lines(
        L, r["line"], MARK[status], text, lst, done, description, due))
    sync()
    with db() as con:
        updated = con.execute("select id from task where path=? and line=?", (r["path"], r["line"])).fetchone()
    return updated["id"]


def add(project, text, description="", due=""):
    if not isinstance(text, str) or not isinstance(description, str) or not isinstance(due, str):
        raise ValueError("title, description and due must be text")
    due = due.strip()
    if due and not DUE.match(due):
        raise ValueError("due must be YYYY-MM-DD or empty")
    text = " ".join(text.split())
    description = " ".join(description.split())
    if not text:
        raise ValueError("empty text")
    if len(text) > TITLE_LIMIT:
        raise ValueError(f"title must be at most {TITLE_LIMIT} characters")
    if len(description) > 2000:
        raise ValueError("description must be at most 2000 characters")
    sync()
    with db() as con:
        r = con.execute("select path from project where name = ?", (project,)).fetchone()
    if not r:
        raise KeyError(project)

    def ins(L):
        i = next((i + 1 for i, x in enumerate(L) if x.strip() == "## Pending"), len(L))
        L.insert(i, render(" ", text, "inbox", None))
        if description:
            L.insert(i + 1, render_description(description))
        if due:
            L.insert(i + 1 + bool(description), f"  Vence: {due}")

    _rewrite(r["path"], ins)
    sync()


def edit_project(project, title, description, tags):
    sync()
    with db() as con:
        r = con.execute("select path from project where name = ?", (project,)).fetchone()
    if not r:
        raise KeyError(project)
    update_project_metadata(r["path"], title, description, tags)
    sync()


def edit_project_context(project, payload):
    sync()
    with db() as con:
        r = con.execute("select path from project where name = ?", (project,)).fetchone()
    if not r:
        raise KeyError(project)
    update_project_context(r["path"], payload)
    sync()


def git(*args, check=True):
    return subprocess.run(["git", "-C", str(DATA), *args], capture_output=True, text=True, check=check)


def export():
    """Write todos.json into the data repo. `updated` only moves when the content does (no noise commits)."""
    cur = state()
    new = {"projects": cur["projects"], "tasks": cur["tasks"]}
    f = DATA / "todos.json"
    old = json.loads(f.read_text()) if f.exists() else {}
    if all(old.get(k) == v for k, v in new.items()):
        return
    f.write_text(json.dumps({**new, "updated": time.time()}, ensure_ascii=False, indent=1) + "\n")


def publish():
    """Data repo = private GitHub repo. The Pages site reads todos.json and queues edits as actions/*.json;
    this applies them to the MEMORY.md files, re-syncs and pushes the new snapshot. Network errors never abort the local sync."""
    if not DATA.exists():
        subprocess.run(["git", "clone", REMOTE, str(DATA)], check=True, capture_output=True)
    git("pull", "--rebase", "--autostash", check=False)
    aliases = {}
    for f in sorted((DATA / "actions").glob("*.json")):
        try:  # edit()/add() validate everything; a stale id or bad payload is just dropped
            a = json.loads(f.read_text())
            if a["op"] == "edit":
                old_id = a["id"]
                current_id = aliases.get(old_id, old_id)
                updated_id = edit(current_id, a.get("status"), a.get("list"),
                                  a.get("text"), a.get("description"), a.get("due"))
                aliases[old_id] = aliases[current_id] = updated_id
            elif a["op"] == "add":
                add(a["project"], a["text"], a.get("description", ""), a.get("due", ""))
            elif a["op"] == "edit_project":
                edit_project(a["project"], a["title"], a.get("description", ""), a.get("tags", []))
            elif a["op"] == "edit_project_context":
                edit_project_context(a["project"], a)
        except (KeyError, ValueError, TypeError) as e:
            print(f"dropped {f.name}: {e}", file=sys.stderr)
        f.unlink()
    sync()
    export()
    git("add", "-A")
    if git("status", "--porcelain").stdout.strip():
        git("commit", "-m", "sync")
        if git("push", check=False).returncode:  # the site may have queued an action meanwhile
            git("pull", "--rebase", check=False)
            git("push", check=False)


CICLO = "Ejecutar ciclo de hoy"


def _flock_held(path):
    # Read /proc/locks instead of trying the lock: grabbing it, even briefly, could make al-dia.sh skip a run.
    # ponytail: matches the inode only, ignores the device (a collision would just show [~] for a while)
    try:
        ino = path.stat().st_ino
        return any(" FLOCK " in x and f":{ino} " in x for x in Path("/proc/locks").read_text().splitlines())
    except OSError:
        return False


def ciclo_entre_medios():
    """Entre Medios (user, 2026-11-27): one «Ejecutar ciclo de hoy» line, [x] once ingest/al-dia.sh finished a run
    today (it writes the day to data/.al-dia.ok), [~] while one runs, else pending."""
    repo = ROOT / "PRY-BITACORA"
    memory, today = repo / "MEMORY.md", date.today().isoformat()
    if not memory.exists():
        return
    try:
        ok = (repo / "data" / ".al-dia.ok").read_text().strip() == today
    except OSError:
        ok = False
    status = "done" if ok else "doing" if _flock_held(repo / "data" / ".al-dia.lock") else "pending"
    lines = memory.read_text().splitlines()
    lst = "inbox"
    for i, x in enumerate(lines):
        p = parse(x)
        if p and p[1].strip() == CICLO:
            if p[0] == status and (status != "done" or p[3] == today):
                return
            lst = p[2]
            del lines[i]
            if i < len(lines) and lines[i].startswith("  Description: "):
                del lines[i]
            break
    header = "## Done" if status == "done" else "## Pending"
    if header not in (x.strip() for x in lines):
        lines += ["", header]
    i = next(i for i, x in enumerate(lines) if x.strip() == header) + 1
    lines.insert(i, render(MARK[status], CICLO, lst, today if status == "done" else None))
    tmp = memory.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.replace(memory)


def auto():
    try:
        ciclo_entre_medios()
    except Exception as e:  # never block the refresh
        print(f"ciclo Entre Medios: {e}", file=sys.stderr)
    try:
        publish() if DATA.exists() else sync()
    except Exception as e:  # offline, remote missing... the local database must still refresh
        print(f"publish failed: {e}", file=sys.stderr)
        sync()


class Handler(BaseHTTPRequestHandler):
    token = os.environ.get("TODOS_TOKEN", "")

    def send(self, code, data=None, message="", raw=None, ctype="application/json"):
        body = raw if raw is not None else json.dumps(
            {"status_code": code, "status": code < 400, "message": message, "data": data}).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        return not self.token or hmac.compare_digest(self.headers.get("X-Token", ""), self.token)

    def do_GET(self):
        if self.path in ("/", "/guia.html"):
            page = "guia.html" if self.path == "/guia.html" else "index.html"
            self.send(200, raw=(HERE / page).read_bytes(), ctype="text/html; charset=utf-8")
        elif self.path == "/api/tasks":
            self.send(200, state(), "Operación exitosa") if self.authed() else self.send(401, message="Unauthorized")
        else:
            self.send(404, message="Not found")

    def do_POST(self):
        # JSON content-type forces a CORS preflight, so other websites can't drive this from a browser
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            return self.send(415, message="JSON only")
        if not self.authed():
            return self.send(401, message="Unauthorized")
        try:
            b = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if self.path == "/api/refresh":
                sync()
            elif self.path == "/api/tasks":
                add(b["project"], b["text"], b.get("description", ""), b.get("due", ""))
            elif self.path.startswith("/api/tasks/"):
                edit(self.path.rsplit("/", 1)[1], b.get("status"), b.get("list"),
                     b.get("text"), b.get("description"), b.get("due"))
            elif self.path.startswith("/api/projects/") and self.path.endswith("/context"):
                project = unquote(self.path.removeprefix("/api/projects/").removesuffix("/context"))
                edit_project_context(project, b)
            elif self.path.startswith("/api/projects/"):
                edit_project(unquote(self.path.removeprefix("/api/projects/")),
                             b["title"], b.get("description", ""), b.get("tags", []))
            else:
                return self.send(404, message="Not found")
            self.send(200, state(), "Operación exitosa")
        except (KeyError, ValueError, TypeError, json.JSONDecodeError) as e:
            self.send(400, message=f"Bad request: {e}")

    def log_message(self, *a):
        pass


def serve():
    host, port = os.environ.get("TODOS_HOST", "127.0.0.1"), int(os.environ.get("TODOS_PORT", 8765))
    if host not in ("127.0.0.1", "localhost", "::1") and not Handler.token:
        sys.exit("Refusing to listen on a network address without TODOS_TOKEN (this app writes files).")
    sync()
    print(f"http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


def hook():
    try:
        cwd = Path(json.load(sys.stdin).get("cwd", "")).resolve()
    except (ValueError, OSError):
        return
    if cwd == ROOT or ROOT in cwd.parents:
        auto()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    {"sync": sync, "init": init, "hook": hook, "serve": serve, "publish": publish, "auto": auto}.get(cmd, lambda: sys.exit(__doc__))()
