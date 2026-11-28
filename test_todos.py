"""python3 test_todos.py — parse/edit/add round trip on a throwaway tree."""
import io, json, os, sys, tempfile
from pathlib import Path

tmp = Path(tempfile.mkdtemp())
os.environ.update(PRYS_ROOT=str(tmp), TODOS_DB=str(tmp / "t.db"), TODOS_DATA=str(tmp / "data"),
                  TODOS_DATA_REMOTE=str(tmp / "remote.git"), GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                  GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
(tmp / "PRY-A" / "repo" / ".git").mkdir(parents=True)
(tmp / "PRY-A" / "repo" / "node_modules").mkdir()
(tmp / "PRY-A" / "repo" / "node_modules" / "MEMORY.md").write_text("- [ ] must be ignored\n")
(tmp / "PRY-A" / "MEMORY.md").write_text(
    "Prose that stays.\n\n## Pending\n- [~] running #1 now\n  Description: keep the current service healthy\n"
    "- [ ] later #someday\n\n## Done\n- [x] shipped ✓2026-01-02\n")
import todos as t

t.sync()
assert (tmp / "PRY-A" / "repo" / "MEMORY.md").exists() and (tmp / "PRY-B").exists() is False
assert (tmp / "MEMORY.md").exists()
s = t.state()
assert {p["name"] for p in s["projects"]} >= {"PRY-A/repo", "PRYs"}, s["projects"]
by = {x["text"]: x for x in s["tasks"]}
assert set(by) == {"running #1 now", "later", "shipped"}, by.keys()
assert by["later"]["list"] == "someday" and by["shipped"]["done"] == "2026-01-02"
assert by["running #1 now"]["status"] == "doing"
assert by["running #1 now"]["description"] == "keep the current service healthy"

t.edit(by["later"]["id"], lst="next")
t.edit(by["running #1 now"]["id"], status="done")
t.add("PRY-A", "  new\n thing ", "A short task with a clear outcome.")
txt = (tmp / "PRY-A" / "MEMORY.md").read_text()
assert txt.startswith("Prose that stays.") and "## Pending\n- [ ] new thing\n  Description: A short task with a clear outcome.\n" in txt
assert "- [ ] later #next\n" in txt and "- [x] running #1 now ✓" in txt, txt
t.edit(by["running #1 now"]["id"], status="pending")
assert "- [ ] running #1 now\n  Description: keep the current service healthy\n" in (tmp / "PRY-A" / "MEMORY.md").read_text()
assert t.edit_project("PRY-A", "Business project", "The final outcome.", ["Identity", "Migration"]) is None
project = next(p for p in t.state()["projects"] if p["name"] == "PRY-A")
assert project == {"name": "PRY-A", "title": "Business project", "description": "The final outcome.",
                   "tags": ["Identity", "Migration"], "context": t.empty_project_context()}
assert "## Project\n- Name: Business project\n- Description: The final outcome.\n- Tags: Identity, Migration\n" in (
    tmp / "PRY-A" / "MEMORY.md").read_text()
t.edit_project_context("PRY-A", {"active": True, "focus": "Prepare the rollout",
                                  "why": "The previous deployment was too risky.",
                                  "next": "Review the migration plan", "decision": "Use a staged rollout"})
project = next(p for p in t.state()["projects"] if p["name"] == "PRY-A")
assert project["context"]["active"] is True
assert project["context"]["focus"] == "Prepare the rollout"
assert project["context"]["why"] == "The previous deployment was too risky."
assert project["context"]["next"] == "Review the migration plan"
assert project["context"]["decisions"][-1]["text"] == "Use a staged rollout"
t.edit_project("PRY-A", "Renamed business project", "The final outcome.", ["Identity", "Migration"])
t.edit_project_context("PRY-A", {"active": False, "focus": "Wait for approval",
                                  "why": "The staged rollout is ready.",
                                  "next": "Resume after approval", "decision": "Pause until approved"})
project = next(p for p in t.state()["projects"] if p["name"] == "PRY-A")
assert project["context"]["active"] is False
assert [entry["text"] for entry in project["context"]["decisions"]] == [
    "Use a staged rollout", "Pause until approved"]
assert "## Context\n- Active: no\n- Focus: Wait for approval\n" in (tmp / "PRY-A" / "MEMORY.md").read_text()
for bad in (lambda: t.edit("nope"), lambda: t.add("PRY-A", " "),
            lambda: t.add("PRY-A", "x" * (t.TITLE_LIMIT + 1)),
            lambda: t.edit(by["later"]["id"], text="x" * (t.TITLE_LIMIT + 1)),
            lambda: t.edit(by["later"]["id"], lst="x"),
            lambda: t.edit_project_context("PRY-A", {"active": 1}),
            lambda: t.edit_project_context("PRY-A", {"active": True, "decision": "x" * 1001})):
    try: bad(); raise SystemExit("expected failure")
    except (KeyError, ValueError): pass

legacy_title = "Legacy completed title that is longer than fifty characters"
with (tmp / "PRY-A" / "MEMORY.md").open("a") as f:
    f.write(f"- [x] {legacy_title} ✓2026-01-03\n  Description: legacy detail\n")
t.sync()
legacy = next(x for x in t.state()["tasks"] if x["text"] == legacy_title)
t.edit(legacy["id"], text=legacy_title, description="Updated legacy detail")
assert legacy_title in (tmp / "PRY-A" / "MEMORY.md").read_text()
try:
    t.edit(legacy["id"], text=legacy_title + " changed")
    raise SystemExit("expected failure for a changed overlong title")
except ValueError:
    pass

os.remove(t.DB); sys.stdin = io.StringIO(json.dumps({"cwd": "/somewhere/else"})); t.hook()
assert not t.DB.exists()  # hook ignores sessions outside the root
sys.stdin = io.StringIO(json.dumps({"cwd": str(tmp / "PRY-A")})); t.hook()
assert t.DB.exists()

# --- publish: site queues actions in the data repo -> local applies them -> pushes todos.json back
import subprocess
sh = lambda *a, cwd=None: subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True).stdout
sh("git", "init", "--bare", "-b", "main", str(tmp / "remote.git"))
seed = tmp / "seed"
sh("git", "clone", str(tmp / "remote.git"), str(seed))
(seed / "actions").mkdir()
(seed / "README.md").write_text("data\n")
later = next(x for x in t.state()["tasks"] if x["text"] == "later")
for i, a in enumerate([{"op": "add", "project": "PRY-A", "text": "from the site", "description": "Queued description"},
                       {"op": "edit", "id": later["id"], "text": "short title", "description": "Queued goal"},
                       {"op": "edit", "id": later["id"], "status": "done"},
                       {"op": "edit_project", "project": "PRY-A", "title": "Edited remotely",
                        "description": "Updated goal", "tags": ["Identity", "Access"]},
                       {"op": "edit_project_context", "project": "PRY-A", "active": True,
                        "focus": "Review permissions", "why": "Access is blocking the release.",
                        "next": "Confirm the role assignment", "decision": "Use app roles"},
                       {"op": "edit", "id": "gone", "status": "done"},          # stale id: dropped, not fatal
                       {"op": "nuke", "id": "x"}]):                             # unknown op: ignored
    (seed / "actions" / f"{i:03d}.json").write_text(json.dumps(a))
sh("git", "add", "-A", cwd=seed); sh("git", "commit", "-m", "seed", cwd=seed); sh("git", "push", "origin", "HEAD:main", cwd=seed)

t.publish()
txt = (tmp / "PRY-A" / "MEMORY.md").read_text()
assert "- [ ] from the site\n  Description: Queued description\n" in txt
assert "- [x] short title #next ✓" in txt and "  Description: Queued goal\n" in txt, txt
assert "- Name: Edited remotely\n- Description: Updated goal\n- Tags: Identity, Access\n" in txt
assert "- Focus: Review permissions\n- Why: Access is blocking the release.\n" in txt
sh("git", "pull", cwd=seed)
pub = json.loads((seed / "todos.json").read_text())
assert {x["text"] for x in pub["tasks"]} >= {"from the site", "short title"}
assert next(x for x in pub["tasks"] if x["text"] == "short title")["description"] == "Queued goal"
project = next(p for p in pub["projects"] if p["name"] == "PRY-A")
assert project["context"]["decisions"][-1]["text"] == "Use app roles"
assert not list((seed / "actions").glob("*.json"))
head = sh("git", "rev-parse", "HEAD", cwd=t.DATA)
t.publish()                                                                     # nothing changed -> no noise commit
assert sh("git", "rev-parse", "HEAD", cwd=t.DATA) == head

# Due dates: "  Vence:" under the description, set, kept on other edits, cleared, validated
dt = next(x for x in t.state()["tasks"] if x["text"] == "new thing")
t.edit(dt["id"], due="2026-12-02")
dt = next(x for x in t.state()["tasks"] if x["text"] == "new thing")
assert dt["due"] == "2026-12-02"
assert "- [ ] new thing\n  Description: A short task with a clear outcome.\n  Vence: 2026-12-02\n" in (tmp / "PRY-A" / "MEMORY.md").read_text()
t.edit(dt["id"], lst="next")
dt = next(x for x in t.state()["tasks"] if x["text"] == "new thing")
assert dt["due"] == "2026-12-02" and dt["list"] == "next"
try:
    t.edit(dt["id"], due="2 dic")
    raise AssertionError("bad due accepted")
except ValueError:
    pass
t.edit(dt["id"], due="")
assert "Vence" not in (tmp / "PRY-A" / "MEMORY.md").read_text()
t.add("PRY-A", "pay card", "Before the cutoff.", "2026-12-09")
assert "- [ ] pay card\n  Description: Before the cutoff.\n  Vence: 2026-12-09\n" in (tmp / "PRY-A" / "MEMORY.md").read_text()

# Entre Medios daily cycle: pending without a run today, done (moved to Done) once al-dia.sh wrote today's date
from datetime import date
bit = tmp / "PRY-BITACORA"
(bit / "data").mkdir(parents=True)
(bit / "MEMORY.md").write_text("## Pending\n- [ ] other\n\n## Done\n")
t.ciclo_entre_medios(); t.ciclo_entre_medios()
assert (bit / "MEMORY.md").read_text().count("- [ ] Ejecutar ciclo de hoy\n") == 1
(bit / "data" / ".al-dia.ok").write_text(date.today().isoformat() + "\n")
t.ciclo_entre_medios()
txt = (bit / "MEMORY.md").read_text()
assert "Ejecutar ciclo de hoy" in txt.split("## Done")[1] and txt.count("Ejecutar ciclo") == 1, txt
(bit / "data" / ".al-dia.ok").write_text("2000-01-01\n")
t.ciclo_entre_medios()
assert "- [ ] Ejecutar ciclo de hoy" in (bit / "MEMORY.md").read_text().split("## Done")[0]
print("ok")
