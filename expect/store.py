"""SQLite store for expectations and their results. One file, owned by this plugin."""
import json
import os
import sqlite3
import threading
import time
import uuid

SCHEMA = """
create table if not exists expectations (
  id text primary key,
  action_id text not null,
  kind text not null,
  source text not null,          -- template:<name> | agent | replay
  summary text not null,         -- one line, no message text
  owner_task text,
  host text,
  created_at real not null,
  deadline real not null,
  probes text not null,          -- json list of probe specs
  state text not null default 'pending',   -- pending | match | surprise | loud | unchecked
  checked_at real,
  results text,                  -- json list of probe results
  not_before real,               -- earliest time the predicted write may carry (tool-call start - skew)
  max_wait real,                 -- latest check: a hard failure before this is rechecked, not surfaced
  next_check real,               -- next recheck time (null = deadline)
  attempts integer not null default 0,
  fire_at real                   -- scheduled/armed action: when it is meant to fire
);
create unique index if not exists idx_exp_action on expectations(action_id, kind);
create table if not exists surprises (
  sig text primary key,
  first_at real not null,
  last_at real not null,
  count integer not null,
  expectation_id text not null,
  surfaced_to text,
  surfaced_at real
);
create table if not exists cursors (name text primary key, value text not null);
"""

# Columns added after 0.1.0 (settle window). Older stores get them by ALTER TABLE.
_NEW_COLS = (("not_before", "real"), ("max_wait", "real"), ("next_check", "real"),
             ("attempts", "integer not null default 0"), ("fire_at", "real"))
_COLS = ["id", "action_id", "kind", "source", "summary", "owner_task", "host", "created_at", "deadline", "probes",
         "not_before", "max_wait", "attempts", "fire_at"]


def _locked(fn):
    def wrapper(self, *a, **kw):
        with self.lock:
            return fn(self, *a, **kw)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


class Store:
    def __init__(self, path):
        self.path = os.path.expanduser(path)
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        # post_tool_call fires from several threads at once (parallel tool calls): one
        # connection shared across threads, every use under one lock.
        self.con = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        self.lock = threading.RLock()
        with self.lock:
            self.con.executescript(SCHEMA)
            have = {r[1] for r in self.con.execute("pragma table_info(expectations)")}
            for name, typ in _NEW_COLS:
                if name not in have:
                    self.con.execute("alter table expectations add column %s %s" % (name, typ))
            self.con.execute("create index if not exists idx_exp_due2 on expectations(state, next_check, deadline)")
            self.con.commit()

    @_locked
    def add(self, action_id, kind, summary, probes, deadline_s=0, source="template", owner_task=None,
            host=None, now=None, max_wait_s=None, not_before=None, fire_at=None):
        """Record one expectation. Same (action_id, kind) twice = no-op (returns None).

        Window: first check at (fire_at or now) + deadline_s (the settle time); a hard failure is
        rechecked with backoff until (fire_at or now) + max_wait_s and only then surfaced.
        max_wait_s defaults to deadline_s (single check, the 0.1.0 behaviour)."""
        now = time.time() if now is None else now
        eid = "x_" + uuid.uuid4().hex[:10]
        base = float(fire_at) if fire_at else now
        settle = float(deadline_s or 0)
        mw = base + max(settle, float(max_wait_s if max_wait_s is not None else settle))
        try:
            with self.con:
                self.con.execute(
                    "insert into expectations(id,action_id,kind,source,summary,owner_task,host,created_at,deadline,probes,"
                    "not_before,max_wait,fire_at) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (eid, action_id, kind, source, summary[:300], owner_task, host, now, base + settle,
                     json.dumps(probes), not_before, mw, fire_at))
        except sqlite3.IntegrityError:
            return None
        return eid

    @_locked
    def due(self, now=None, limit=200):
        now = time.time() if now is None else now
        cur = self.con.execute(
            "select " + ",".join(_COLS) + " from expectations"
            " where state='pending' and coalesce(next_check, deadline)<=? order by coalesce(next_check, deadline)"
            " limit ?", (now, limit))
        out = []
        for row in cur.fetchall():
            d = dict(zip(_COLS, row))
            d["probes"] = json.loads(d["probes"])
            if d["max_wait"] is None:
                d["max_wait"] = d["deadline"]
            out.append(d)
        return out

    @_locked
    def recheck(self, eid, next_check, results, now=None):
        """Still failing inside its window: stay pending, check again at next_check."""
        with self.con:
            self.con.execute("update expectations set next_check=?, attempts=attempts+1, results=?, checked_at=?"
                             " where id=?", (next_check, json.dumps(results, default=str),
                                             time.time() if now is None else now, eid))

    @_locked
    def pending_files(self):
        """(id, path) of pending file expectations, for supersede-by-later-move/remove."""
        out = []
        for eid, probes in self.con.execute(
                "select id, probes from expectations where state='pending' and kind in ('file_written','file_patched')"):
            for p in json.loads(probes):
                if p.get("type") == "file" and p.get("path"):
                    out.append((eid, p["path"]))
        return out

    @_locked
    def cron_hosts(self, job_id):
        """Hosts observed for an exact job id in polled cron_run action ids; None = local."""
        rows = self.con.execute(
            "select action_id, host from expectations where kind='cron_run'"
            " and action_id >= 'cron:' and action_id < 'cron;' and action_id like ?",
            ("cron:%:" + job_id + ":%",))
        return {host for action_id, host in rows if action_id.split(":")[-2] == job_id}

    @_locked
    def settle(self, eid, state, results, now=None):
        with self.con:
            self.con.execute("update expectations set state=?, results=?, checked_at=? where id=?",
                             (state, json.dumps(results, default=str), time.time() if now is None else now, eid))

    @_locked
    def note_surprise(self, sig, eid, now=None):
        """Returns the new count for this signature (1 = first time)."""
        now = time.time() if now is None else now
        with self.con:
            row = self.con.execute("select count from surprises where sig=?", (sig,)).fetchone()
            if row:
                self.con.execute("update surprises set count=count+1, last_at=? where sig=?", (now, sig))
                return row[0] + 1
            self.con.execute("insert into surprises(sig,first_at,last_at,count,expectation_id) values(?,?,?,1,?)",
                             (sig, now, now, eid))
            return 1

    @_locked
    def forget_surprise(self, sig):
        with self.con:
            self.con.execute("delete from surprises where sig=?", (sig,))

    @_locked
    def mark_surfaced(self, sig, where):
        with self.con:
            self.con.execute("update surprises set surfaced_to=?, surfaced_at=? where sig=?", (where, time.time(), sig))

    @_locked
    def cursor(self, name, default=None):
        row = self.con.execute("select value from cursors where name=?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    @_locked
    def set_cursor(self, name, value):
        with self.con:
            self.con.execute("insert or replace into cursors(name,value) values(?,?)", (name, json.dumps(value)))

    @_locked
    def counts(self, since=None):
        q = ("select case when state='pending' and fire_at is not null and fire_at>? then 'armed' else state end,"
             " count(*) from expectations")
        args = [time.time()]
        if since:
            q += " where created_at>=?"
            args.append(since)
        q += " group by 1"
        return dict(self.con.execute(q, args).fetchall())
