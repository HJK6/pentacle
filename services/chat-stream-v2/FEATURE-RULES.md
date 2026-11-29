# Rules for new daemon features

1. **Choose the Store connection by what the read controls.** Independent, advisory
   reads of main-database tables may use `Store.read` on the advisory reader.
   Use `Store.submit` for every write and for reads that are actor-scoped, decide an
   effect, require ordering with a write, or use connection-local state.
   This keeps effect decisions in the writer's ordering and scope.

2. **Keep new work out of the chat append transaction.**
   This keeps feature latency and failures from delaying or rolling back chat appends.

3. **React to commits through [`CommitWake`](commit_wake.py).** Each feature owns one wake.
   Chat core signals it after commit and leaves feature names to the wiring.
   `wake()` and `schedule_at()` run in memory and never await. The consumer waits, then runs its own pass.
   The feature owns its deadline, idle fallback and boot pass, and recovers missed work from durable rows.
   The closed-awaiter sweep and Queued Send now use this pattern.
   This keeps feature work off the append path and lets it recover after restart.

4. **Check for work before touching files or the network on a timer.** Return when there
   is no work. If an input change can wake the feature, use that wake instead of polling.
   This avoids idle I/O.

5. **Give each feature's Store calls one unique name prefix.** Add it to `GROUPS` in
   [`store_call_diag.py:31`](store_call_diag.py#L31) so it appears in the hourly groups.
   This makes each feature's Store cost visible.

6. **Document how to rebuild derived state.** Name its source of truth and the rebuild procedure.
   This makes the derived state recoverable.

7. **Load the path list in every new entry point.** Call [`module_paths.install()`](module_paths.py) before its first flat import, so modules in domain folders keep their flat import names.
