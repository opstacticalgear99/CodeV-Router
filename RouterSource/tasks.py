"""Local Mac Router task queue. Only the local, reviewed CLI accepts commands."""
import argparse
import base64
import contextlib
import fcntl
from graphlib import TopologicalSorter
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

ROOT = Path.home() / "Library/Application Support/CodeVRouter/Tasks"
SCRIPT = Path(__file__).resolve()
LABEL = "com.codev.router.tasks"
DEFAULTS = dict(fileMB=50, totalMB=100, seconds=60, refresh=2, retention=30,
                parallel=1, awake=True, previewWidth=1280, previewMB=2)
LIMITS = dict(fileMB=1000000, totalMB=10000000, seconds=86400, refresh=60,
              retention=3650, parallel=8, previewWidth=4096, previewMB=16)
ACTIVE = ("starting", "running", "paused", "stopping")
FINAL = ("completed", "failed", "cancelled", "interrupted")


@contextlib.contextmanager
def database():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(ROOT / "queue.sqlite", timeout=10)) as db:
        db.row_factory = sqlite3.Row
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY, token TEXT UNIQUE, created REAL, started REAL, ended REAL,
                state TEXT, title TEXT, cwd TEXT, command TEXT, output TEXT, thread TEXT,
                code INTEGER, control TEXT DEFAULT '', progress REAL, error TEXT DEFAULT '',
                delivered INTEGER DEFAULT 0, elapsed REAL DEFAULT 0)""")
            db.execute("CREATE TABLE IF NOT EXISTS config(name TEXT PRIMARY KEY,value TEXT)")
            db.execute("""CREATE TABLE IF NOT EXISTS workflow_steps(
                job TEXT PRIMARY KEY, workflow TEXT NOT NULL, step TEXT NOT NULL,
                dependencies TEXT NOT NULL, acceptance TEXT NOT NULL, base TEXT NOT NULL,
                branch TEXT NOT NULL, worktree TEXT NOT NULL, pr INTEGER,
                executed INTEGER NOT NULL DEFAULT 0, feedback TEXT NOT NULL DEFAULT '[]')""")
            yield db


def settings(db):
    return {**DEFAULTS, **{k:json.loads(v) for k,v in db.execute("SELECT * FROM config")}}


def configure(db, changes):
    for k, v in changes.items():
        if k == "awake":
            if type(v) is not bool:
                raise ValueError(k)
        elif k not in LIMITS or type(v) != int or not 1 <= v <= LIMITS[k]:
            raise ValueError(k)
        db.execute("INSERT OR REPLACE INTO config VALUES(?,?)", (k, json.dumps(v)))


def route(config, spec):
    local = (spec.platform == "mac" or spec.monitor or spec.media or spec.file_mb >= config["fileMB"]
             or spec.total_mb >= config["totalMB"])
    if not local:
        return "mount"
    return "queue" if spec.monitor or spec.duration >= config["seconds"] else "direct"


def ensure_service():
    domain = "gui/" + str(os.getuid())
    ctl = ["/bin/launchctl"]
    if subprocess.run(ctl + ["print", domain + "/" + LABEL], stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode == 0:
        return
    if SCRIPT != Path("/Applications/CodeV.app/Contents/Resources/RouterSource/tasks.py"):
        raise ValueError("Start the task service from an installed CodeV")
    target = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    target.parent.mkdir(parents=True, exist_ok=True)
    data = plistlib.dumps(dict(Label=LABEL, ProgramArguments=["/usr/bin/python3","-B",str(SCRIPT),"serve"],
                                RunAtLoad=True, KeepAlive=True, AbandonProcessGroup=True,
                                ThrottleInterval=10, Umask=0o077))
    with (ROOT / "setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.exists() and target.read_bytes() != data:
            raise ValueError("Different task service configuration already exists")
        if not target.exists():
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
                tmp.write(data)
            os.replace(tmp.name, target)
        if subprocess.run(ctl + ["bootstrap",domain,str(target)],stderr=subprocess.DEVNULL).returncode:
            subprocess.run(ctl + ["print",domain+"/"+LABEL],stdout=subprocess.DEVNULL,check=True)


def ensure_workflow_service():
    ensure_service()
    heartbeat = ROOT / "heartbeat"
    def ready():
        return (heartbeat.exists() and time.time()-heartbeat.stat().st_mtime<12
                and heartbeat.read_text() == "workflow-v1")
    if ready():
        return
    if heartbeat.exists() and time.time()-heartbeat.stat().st_mtime < 12:
        subprocess.run(["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}"],
                       check=True, timeout=8)
    for _ in range(20):
        if ready():
            return
        time.sleep(.25)
    raise ValueError("Task service not ready")


def submit(db, title, cwd, command, output="", thread="", token=None):
    folder = Path(cwd).resolve(strict=True)
    if not Path(cwd).is_absolute() or not folder.is_dir() or not command.strip() or not title.strip():
        raise ValueError("Enter a name, absolute working directory, and command")
    if output:
        output = str((folder / output).resolve())
    job = uuid.uuid4().hex
    db.execute("""INSERT INTO jobs(id,token,created,state,title,cwd,command,output,thread)
                  VALUES(?,?,?,'queued',?,?,?,?,?) ON CONFLICT(token) DO NOTHING""",
               (job,token,time.time(),title,str(folder),command,output,thread))
    if token:
        job = db.execute("SELECT id FROM jobs WHERE token=?", (token,)).fetchone()[0]
    return job


def git(folder, *args):
    return subprocess.check_output(["/usr/bin/git", "-C", str(folder), *args],
                                   stderr=subprocess.STDOUT, text=True, timeout=30).strip()


def submit_workflow(db, plan, token=None):
    steps = plan.get("steps")
    cwd = Path(plan["cwd"])
    if not cwd.is_absolute() or not isinstance(steps, list) or not 1 <= len(steps) <= 50:
        raise ValueError("Workflow requires absolute working directory and 1–50 steps")
    graph = {}
    for step in steps:
        key = step["id"]
        deps = step.get("after", [])
        if (not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", key)
                or key in graph or not isinstance(deps, list)
                or any(not isinstance(dep, str) for dep in deps)
                or type(step.get("readOnly", False)) is not bool
                or not isinstance(step.get("accept"), str) or not step["accept"].strip()):
            raise ValueError("Check step ID, dependencies, read‑only settings, and acceptance command")
        pr = step.get("pr")
        if pr is not None and (type(pr) is not int or pr < 1):
            raise ValueError("PR number must be a positive integer")
        graph[key] = deps
    if any(set(deps) - graph.keys() for deps in graph.values()):
        raise ValueError("Dependency step does not exist")
    try:
        order = list(TopologicalSorter(graph).static_order())
    except ValueError as exc:
        raise ValueError("Step dependencies contain a cycle") from exc
    if token:
        existing = db.execute("SELECT job,workflow FROM workflow_steps WHERE workflow=?", (token,)).fetchall()
        if existing:
            return dict(workflow=token, jobs=[row["job"] for row in existing])
    workflow = token or uuid.uuid4().hex
    repo = Path(git(cwd, "rev-parse", "--show-toplevel"))
    base = git(repo, "rev-parse", "HEAD")
    jobs = {}
    by_id = {step["id"]: step for step in steps}
    with db:
        for key in order:
            step = by_id[key]
            job = submit(db, step.get("title", key), str(cwd), step["command"], thread=plan.get("thread", ""))
            branch = "" if step.get("readOnly") else "codex/task-" + job
            worktree = str(ROOT / "worktrees" / job) if branch else ""
            db.execute("""INSERT INTO workflow_steps(job,workflow,step,dependencies,acceptance,base,branch,worktree,pr)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                       (job,workflow,key,json.dumps({dep:jobs[dep] for dep in graph[key]}),
                        step["accept"],base,branch,worktree,step.get("pr")))
            jobs[key] = job
    return dict(workflow=workflow, jobs=list(jobs.values()))


def step_context(db, row, step):
    folder = Path(row["cwd"])
    worktree = Path(step["worktree"]) if step["worktree"] else None
    if worktree:
        repo = Path(git(folder, "rev-parse", "--show-toplevel"))
        if not worktree.exists():
            worktree.parent.mkdir(mode=0o700, exist_ok=True)
            branches = git(repo, "branch", "--list", step["branch"])
            args = (str(worktree), step["branch"]) if branches else (
                "-b", step["branch"], str(worktree), step["base"])
            git(repo, "worktree", "add", *args)
        if (Path(git(worktree, "rev-parse", "--show-toplevel")).resolve() != worktree.resolve()
                or git(worktree, "branch", "--show-current") != step["branch"]):
            raise ValueError("Task working tree or branch has changed")
        folder = worktree / folder.relative_to(repo)
    dependencies = {}
    for name, ident in json.loads(step["dependencies"]).items():
        dep = db.execute("""SELECT jobs.cwd,workflow_steps.branch,workflow_steps.worktree FROM jobs
                         JOIN workflow_steps ON workflow_steps.job=jobs.id WHERE jobs.id=?""", (ident,)).fetchone()
        dependencies[name] = dict(dep)
    return folder, {**os.environ, "CODEV_STEP_DEPENDENCIES":json.dumps(dependencies),
                    "CODEV_STEP_WORKTREE":str(worktree or ""), "CODEV_STEP_BRANCH":step["branch"]}


def tail(job, size=8192):
    path = ROOT / (job + ".log")
    try:
        with path.open("rb") as f:
            f.seek(max(0,os.fstat(f.fileno()).st_size-size))
            return f.read().decode(errors="replace")
    except FileNotFoundError:
        return ""


def finish(job, state, code=None, error=""):
    with database() as db:
        db.execute("""UPDATE jobs SET state=?,ended=?,code=?,error=?,control='',
                    progress=CASE WHEN ?='completed' THEN 100 ELSE progress END
                    WHERE id=? AND ended IS NULL""", (state,time.time(),code,error,state,job))


def work(job):
    with (ROOT / (job+".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with database() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=? AND state='starting'",(job,)).fetchone()
            if not row:
                return
            awake = settings(db)["awake"]
            step = db.execute("SELECT * FROM workflow_steps WHERE job=?", (job,)).fetchone()
            db.execute("UPDATE jobs SET state='running',started=? WHERE id=?",(time.time(),job))
        if row["control"] == "cancel":
            finish(job,"cancelled")
            return
        proc = None
        try:
            folder, env = row["cwd"], None
            if step:
                with database() as db:
                    folder, env = step_context(db,row,step)
            if awake:
                subprocess.Popen(["/usr/bin/caffeinate","-i","-w",str(os.getpid())])
            with (ROOT / (job+".log")).open("ab") as log:
                phases = [] if step and step["executed"] else [("Run",row["command"])]
                if step:
                    phases.append(("Verify",step["acceptance"]))
                for phase, command in phases:
                    if step:
                        with database() as db:
                            if db.execute("SELECT control FROM jobs WHERE id=?", (job,)).fetchone()[0] == "cancel":
                                finish(job,"cancelled")
                                return
                        log.write(("\nOperator · "+phase+"\n"+command+"\n").encode())
                        log.flush()
                    proc = subprocess.Popen(["/bin/sh","-c",command],cwd=folder,env=env,
                                            stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
                    outcome = supervise(job,proc,row["output"])
                    if outcome is None:
                        return
                    code, error = outcome
                    if code or error:
                        finish(job,"failed",code,error or (phase+" failed" if step else ""))
                        return
                    if step and phase=="Run":
                        with database() as db:
                            db.execute("UPDATE workflow_steps SET executed=1 WHERE job=?", (job,))
                finish(job,"completed",0)
        except BaseException as exc:
            if proc and proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid,signal.SIGKILL)
                proc.wait()
            finish(job,"failed",error=str(exc))


def supervise(job, proc, output):
    state = "running"
    elapsed = 0
    tick = time.monotonic()
    progress = None
    while proc.poll() is None:
        now = time.monotonic()
        if state == "running":
            elapsed += now-tick
        tick = now
        with database() as db:
            control = db.execute("SELECT control FROM jobs WHERE id=?", (job,)).fetchone()[0]
        if control:
            with contextlib.suppress(ProcessLookupError):
                if control == "cancel":
                    state = "stopping"
                    os.killpg(proc.pid,signal.SIGCONT)
                    os.killpg(proc.pid,signal.SIGTERM)
                else:
                    os.killpg(proc.pid,signal.SIGSTOP if control=="pause" else signal.SIGCONT)
                    state = "paused" if control=="pause" else "running"
        matches = re.findall(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s*%", tail(job,4096))
        if matches:
            progress = min(100,float(matches[-1]))
        with database() as db:
            db.execute("""UPDATE jobs SET state=?,elapsed=?,progress=?,
                       control=CASE WHEN control=? THEN '' ELSE control END WHERE id=?""",
                       (state,elapsed,progress,control,job))
        if state == "stopping":
            time.sleep(1)
            try:
                os.killpg(proc.pid,signal.SIGKILL)
            except (PermissionError, ProcessLookupError):
                # Darwin can report EPERM when the group contains only the exited leader.
                proc.wait(timeout=2)
            proc.wait()
            finish(job,"cancelled",proc.returncode)
            return
        time.sleep(1)
    missing = output and not Path(output).exists()
    return proc.returncode, "Specified output file not found" if missing else ""


def schedule():
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        config = settings(db)
        busy = 0
        for row in db.execute("SELECT * FROM jobs WHERE ended IS NULL AND state!='queued'").fetchall():
            job = row["id"]
            if time.time()-row["started"] > 15:
                with (ROOT / (job+".lock")).open("a") as lock:
                    try:
                        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        db.execute("UPDATE jobs SET state='interrupted',ended=? WHERE id=?",(time.time(),job))
                        continue
            busy += 1
        jobs = db.execute("""SELECT jobs.id FROM jobs LEFT JOIN workflow_steps step ON step.job=jobs.id
                          WHERE jobs.state='queued' AND NOT EXISTS (
                              SELECT 1 FROM json_each(step.dependencies) dep
                              LEFT JOIN jobs predecessor ON predecessor.id=dep.value
                              WHERE predecessor.state IS NOT 'completed')
                          ORDER BY jobs.created LIMIT ?""",
                          (max(0,config["parallel"]-busy),)).fetchall()
        for job, in jobs:
            db.execute("UPDATE jobs SET state='starting',started=? WHERE id=?",(time.time(),job))
    for job, in jobs:
        try:
            subprocess.Popen([sys.executable,"-B",str(SCRIPT),"worker",job],start_new_session=True)
        except OSError as exc:
            finish(job,"failed",error=str(exc))


def cleanup():
    with database() as db:
        cutoff = time.time()-settings(db)["retention"]*86400
        rows = db.execute("""SELECT id FROM jobs WHERE ended<? AND (id NOT IN (SELECT job FROM workflow_steps)
            OR id IN (SELECT s.job FROM workflow_steps s WHERE s.workflow NOT IN (
                SELECT step.workflow FROM workflow_steps step JOIN jobs j ON j.id=step.job
                WHERE j.ended IS NULL OR j.ended>=?)))""", (cutoff,cutoff)).fetchall()
        for job, in rows:
            for suffix in (".log",".lock"):
                (ROOT / (job+suffix)).unlink(missing_ok=True)
        db.executemany("DELETE FROM workflow_steps WHERE job=?", rows)
        db.executemany("DELETE FROM jobs WHERE id=?", rows)


def serve():
    with (ROOT / "daemon.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        stamp = ROOT / "heartbeat"
        startup = ROOT / "heartbeat.starting"
        startup.write_text("workflow-v1")
        startup.replace(stamp)
        last = 0
        while True:
            if time.time()-last > 3600:
                cleanup()
                last = time.time()
            schedule()
            stamp.touch()
            time.sleep(2)


def snapshot(db):
    stamp = ROOT/"heartbeat"
    rows = db.execute("""SELECT jobs.id,title,state,created,started,ended,elapsed,progress,output,
                      thread,code,error,control,delivered,cwd,workflow,step,acceptance,branch,worktree,pr,
                      feedback,executed, (SELECT group_concat(dep.key, ', ') FROM json_each(s.dependencies) dep
                        LEFT JOIN jobs predecessor ON predecessor.id=dep.value
                        WHERE predecessor.state IS NOT 'completed') AS waiting
                      FROM jobs LEFT JOIN workflow_steps s ON s.job=jobs.id ORDER BY created DESC""")
    return dict(online=stamp.exists() and time.time()-stamp.stat().st_mtime<12,
                jobs=[dict(row) for row in rows],settings=settings(db))


def resources():
    info = {}
    try:
        values = subprocess.check_output(["/bin/ps","-A","-o","%cpu=,rss="],text=True,timeout=3)
        rows = [line.split() for line in values.splitlines() if line.strip()]
        info["cpu"] = round(sum(float(r[0]) for r in rows)/(os.cpu_count() or 1))
        info["rss"] = round(sum(int(r[1]) for r in rows)/1048576,1)
        data = subprocess.check_output(["/usr/sbin/ioreg","-r","-c","IOAccelerator","-l"],timeout=3)
        gpu = re.search(rb'"Device Utilization %"\s*=\s*(\d+)',data)
        if gpu:
            info["gpu"] = int(gpu[1])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return info


def preview(output, config):
    path = Path(output)
    if not path.is_file():
        raise ValueError("No output file available")
    width = str(config["previewWidth"])
    with tempfile.TemporaryDirectory() as tmp:
        image = Path(tmp)/"preview.jpg"
        if path.suffix.lower() in {".mp4",".mov",".mkv",".webm",".avi",".m4v"}:
            cmd = ["/Volumes/Data/Projects/Utility/bin/ffmpeg","-nostdin","-v","error",
                   "-protocol_whitelist","file","-i",str(path),"-frames:v","1","-vf",
                   f"scale={width}:{width}:force_original_aspect_ratio=decrease",str(image)]
        else:
            cmd = ["/usr/bin/sips","-Z",width,"-s","format","jpeg",str(path),"--out",str(image)]
        subprocess.run(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=20,check=True)
        if not image.exists() or image.stat().st_size > config["previewMB"]*1000000:
            raise ValueError("Unable to preview or preview size exceeds limit")
        return {"image":base64.b64encode(image.read_bytes()).decode()}


def operation(db, action, job, ended=None):
    row = db.execute("SELECT * FROM jobs WHERE id=?",(job,)).fetchone()
    if not row:
        raise ValueError("Task not found")
    state = row["state"]
    step = db.execute("SELECT * FROM workflow_steps WHERE job=?", (job,)).fetchone()
    if action=="preview":
        return preview(row["output"],settings(db))
    if action=="log":
        command = step["acceptance"] if step and step["executed"] else row["command"]
        return dict(command=command,text="Operator · "+row["command"]+"\n"+tail(job),
                    cwd=(step["worktree"] if step else "") or row["cwd"],output=row["output"])
    if action=="diff" and step and step["worktree"]:
        folder = Path(step["worktree"])
        if not folder.is_dir():
            raise ValueError("Working tree not yet created")
        summary = git(folder,"diff","--no-ext-diff","--stat",step["base"],"--")
        changes = git(folder,"status","--short","--untracked-files=normal")
        with tempfile.TemporaryFile() as out:
            subprocess.run(["/usr/bin/git","-C",str(folder),"diff","--no-ext-diff",step["base"],"--"],
                           stdout=out,check=True,timeout=15)
            out.seek(0)
            diff = out.read(24001)
        text = "\n\n".join(part for part in (summary,changes,diff[:24000].decode(errors="replace")) if part)
        return dict(text=(text or "No file changes")+("\n… View remaining diffs in working tree" if len(diff)>24000 else ""))
    if action=="feedback" and step and step["pr"]:
        gh = shutil.which("gh") or "/opt/homebrew/bin/gh"
        fields = "url,reviewDecision,reviews,statusCheckRollup"
        raw = subprocess.run([gh,"pr","view",str(step["pr"]),"--json",fields], cwd=row["cwd"],
                             capture_output=True,text=True,timeout=20)
        if raw.returncode:
            raise ValueError(raw.stderr.strip()[:300] or "Failed to read PR")
        data = json.loads(raw.stdout)
        checks = [check.get("name") or check.get("context") or "CI" for check in data["statusCheckRollup"]
                  if (check.get("conclusion") or check.get("state")) in {"FAILURE","ERROR","TIMED_OUT","ACTION_REQUIRED","STARTUP_FAILURE"}]
        feedback = [dict(text="CI failed · "+name, url=data["url"]+"/checks") for name in checks]
        if data["reviewDecision"] == "CHANGES_REQUESTED":
            feedback.append(dict(text="PR requires modification",url=data["url"]))
        latest = {}
        for review in data["reviews"]:
            author = (review.get("author") or {}).get("login")
            if author and review.get("state") in ("CHANGES_REQUESTED", "APPROVED", "DISMISSED"):
                latest[author] = review
        for author, review in latest.items():
            if review["state"]=="CHANGES_REQUESTED":
                feedback.append(dict(text=author+" · "+(review.get("body") or "Suggest modification")[:360],url=data["url"]))
        db.execute("UPDATE workflow_steps SET feedback=? WHERE job=?", (json.dumps(feedback),job))
        return dict(feedback=feedback)
    if action=="status":
        return dict(id=job,state=state,progress=row["progress"],code=row["code"],
                    output=row["output"],error=row["error"],log=tail(job,1500))
    if action=="ack" and state in FINAL:
        db.execute("UPDATE jobs SET delivered=1 WHERE id=? AND (? IS NULL OR ended=?)",(job,ended,ended))
    elif action=="retry" and state in FINAL:
        if step and state!="completed":
            db.execute("""UPDATE jobs SET state='queued',started=NULL,ended=NULL,code=NULL,control='',
                        progress=NULL,error='',elapsed=0,delivered=0 WHERE id=?""", (job,))
            return dict(id=job)
        if step:
            raise ValueError("Step passed acceptance")
        return dict(id=submit(db,row["title"],row["cwd"],row["command"],row["output"],row["thread"]))
    elif action=="cancel" and state=="queued":
        db.execute("UPDATE jobs SET state='cancelled',ended=? WHERE id=?",(time.time(),job))
    elif ((action=="pause" and state=="running") or (action=="resume" and state=="paused")
          or (action=="cancel" and state in ACTIVE)):
        db.execute("UPDATE jobs SET control=? WHERE id=? AND state=? AND control=''",(action,job,state))
    else:
        raise ValueError("Task status has changed, please refresh")
    return {}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action",choices=["serve","worker","list","settings","log","diff","preview","ack","status",
                                         "pause","resume","cancel","retry","submit","workflow","feedback","route","run"])
    parser.add_argument("id",nargs="?")
    parser.add_argument("--cwd",default=os.getcwd())
    parser.add_argument("--title",default="Local Mac")
    parser.add_argument("--command")
    parser.add_argument("--output",default="")
    parser.add_argument("--thread",default=os.getenv("CODETUBE_TASK_THREAD",""))
    parser.add_argument("--ended",type=float)
    parser.add_argument("--file-mb",type=float,default=0)
    parser.add_argument("--input",action="append",default=[])
    parser.add_argument("--total-mb",type=float,default=0)
    parser.add_argument("--duration",type=float,default=0)
    parser.add_argument("--media",action="store_true")
    parser.add_argument("--monitor",action="store_true")
    parser.add_argument("--platform",choices=["auto","mac"],default="auto")
    args = parser.parse_args()
    action = args.action
    if action=="serve":
        return serve()
    if action=="worker":
        if not re.fullmatch("[0-9a-f]{32}",args.id or ""):
            parser.error("invalid worker id")
        return work(args.id)
    if action=="workflow":
        plan = json.loads(args.id)
        if not isinstance(plan, dict):
            raise ValueError("Enter the workflow JSON object")
        scope = os.getenv("CODETUBE_TASK_SCOPE")
        token = hashlib.sha256(json.dumps([scope,plan],sort_keys=True).encode()).hexdigest() if scope else None
        ensure_workflow_service()
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            return submit_workflow(db,plan,token)
    with database() as db:
        if action in ("route","run"):
            if args.input:
                sizes = [(Path(args.cwd)/path).stat().st_size/1000000 for path in args.input]
                args.file_mb = max(args.file_mb,max(sizes))
                args.total_mb = max(args.total_mb,sum(sizes))
            target = route(settings(db),args)
            if action=="route" or target=="mount":
                return {"route":target,"executed":False}
            if target=="direct":
                if not args.command:
                    parser.error("--command is required")
                sys.exit(subprocess.call(["/bin/sh","-c",args.command],cwd=args.cwd))
        if action in ("submit","run","retry","list"):
            stamp = ROOT/"heartbeat"
            if not stamp.exists() or time.time()-stamp.stat().st_mtime >= 12:
                ensure_service()
        if action in ("submit","run"):
            if not args.command:
                parser.error("--command is required")
            scope = os.getenv("CODETUBE_TASK_SCOPE")
            request = {key:value for key,value in vars(args).items() if key!="ended"}
            token = hashlib.sha256(json.dumps([scope,request]).encode()).hexdigest() if scope else None
            return dict(id=submit(db,args.title,args.cwd,args.command,args.output,args.thread,token))
        if action=="settings":
            configure(db,json.loads(args.id))
            return settings(db)
        if action=="list":
            return dict(snapshot(db),resources=resources())
        if action not in ("preview","log","diff","status","feedback"):
            db.execute("BEGIN IMMEDIATE")
        return operation(db,action,args.id,args.ended)


if __name__=="__main__":
    try:
        result = main()
        if result is not None:
            print(json.dumps(result,ensure_ascii=False))
    except Exception as exc:
        sys.exit(str(exc))
