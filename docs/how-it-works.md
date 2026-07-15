# How it works

This project has two independent tools. They don't depend on each other --
use either one on its own, or both together.

1. **merge_worktree_back.py** -- runs once, at the end of a session, to fold
   a session worktree's branch back into your target branch.
2. **session_resume_watch.ps1** -- runs on a recurring schedule, to relaunch
   an interrupted session once a usage-limit reset has passed.

---

## 1. SessionEnd -> merge-back flow

Claude Code can run each session in its own git worktree, on its own branch
(`claude/<session-name>` by default). That isolates in-progress work from
your target branch, but the work needs to get back to the target branch
somehow. `merge_worktree_back.py`, wired up as a `SessionEnd` hook, does
that automatically.

```
 SessionEnd hook fires
         |
         v
 +-------------------------+
 | resolve worktree's repo |
 | (git rev-parse --show-  |
 |  toplevel)              |
 +-------------------------+
         |
         v
   is HEAD on a branch matching
   --branch-prefix (default "claude/")? ----no----> exit 0 (nothing to do)
         |
        yes
         v
 +-------------------------+
 | commit anything loose   |
 | in the worktree         |
 | (git add -A && commit)  |
 +-------------------------+
         |
         v
   anything ahead of the          --no----> exit 0 (already merged)
   target branch?
         |
        yes
         v
   target branch mid-merge/       --yes---> notify + defer, exit 0
   rebase already (MERGE_HEAD)?
         |
        no
         v
 +-------------------------+
 | acquire merge_back.lock |----timeout---> notify + defer, exit 0
 | (stale lock >30min is   |
 |  auto-removed)          |
 +-------------------------+
         |
         v
   is the main working tree's
   HEAD already on the target
   branch?
    |                      |
   yes                     no
    |                      |
    v                      v
 merge branch          merge inside a throwaway worktree,
 directly there        sparse-checked-out to the repo root only,
    |                  pinned to the target branch
    |                      |
    +----------+-----------+
               v
        merge conflict? ----yes----> git merge --abort
               |                     target branch untouched
               no                    notify "resolve manually"
               |                     exit 0
               v
        target branch now has
        the session's commits
               |
               v
        release lock, exit 0
```

Key properties:

- **Never pushes.** Everything happens on your local clone. Push the target
  branch yourself, on whatever cadence you push normally.
- **Never touches a non-session branch's commits.** Only branches matching
  `--branch-prefix` are ever committed to or merged from.
- **Conflicts never leave a half-merged state.** `git merge --abort` runs
  immediately on any conflict; the target branch is guaranteed to be exactly
  what it was before the hook ran.
- **Concurrency-safe.** If several session worktrees finish around the same
  time, the lockfile serializes them one at a time instead of racing.

See `scripts/merge_worktree_back.py` for the exact implementation, and
`examples/settings.json.example` for the hook wiring.

---

## 2. Resume-watcher state machine

`session_resume_watch.ps1` is designed to be invoked frequently (every 15-30
minutes is typical) by a scheduler, and to be a no-op almost every time it
runs. It only does something on the run where a flag file exists *and* its
reset time has passed.

```
                    +-------------------+
                    |  watcher invoked   |
                    |  (scheduled task)  |
                    +---------+----------+
                              |
                              v
                  flag file exists?  --no--> exit 0 (idle)
                              |
                             yes
                              v
                  flag file readable & well-formed?
                  ("<reset-timestamp>|<prompt>")
                    |                    |
                    no                  yes
                    v                    v
          rename to .bad          reset timestamp in the future?
          log + exit               |                    |
                                   yes                  no
                                    |                    v
                              exit 0 (still     rename flag to .done
                              in the usage-      (one-shot consume,
                              limit window)      BEFORE launching anything)
                                                         |
                                                         v
                                              claude CLI resolvable?
                                              (explicit path, PATH,
                                               or npm global fallback)
                                                 |                |
                                                 no               yes
                                                 v                v
                                         log clear error   notify "resuming"
                                         notify if          launch
                                         configured,        `claude -c -p <prompt>`
                                         exit 1              with a MaxSessionHours
                                                              safety timeout
                                                                    |
                                                        +-----------+-----------+
                                                        |                       |
                                                  timed out               exited normally
                                                        |                       |
                                                        v                       v
                                              stop the process        exit code / output
                                              log + notify            matched against an
                                              exit 0                  auth-failure pattern?
                                                                          |          |
                                                                        yes         no
                                                                          v          v
                                                                  notify "likely   notify
                                                                  subscription     "resumed
                                                                  issue"           successfully"
                                                                          |          |
                                                                          +----+-----+
                                                                               v
                                                                            exit 0
```

Key properties:

- **One-shot consumption.** The flag file is renamed to `.done` *before* the
  Claude CLI is launched, so a hang, crash, or double-invocation of the
  watcher can never fire the resume twice for the same flag.
- **No silent failure.** If the `claude` CLI can't be found, or the relaunch
  fails/doesn't authenticate, that's logged and (if `-NotifyCommand` is set)
  reported -- never just swallowed.
- **Bounded runtime.** `-MaxSessionHours` (default 5) caps how long the
  watcher will wait on the relaunched session before giving up and stopping
  it, so a hung headless invocation can't pin the scheduled task forever.

See `scripts/session_resume_watch.ps1` for the exact implementation, and
`examples/register_resume_task.example.ps1` for one way to schedule it.
