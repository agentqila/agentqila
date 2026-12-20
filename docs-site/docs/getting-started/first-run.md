# First run

After the [quick start](quick-start.md), `aq up` has the dashboard and proxy running and `aq init` has pointed your client or app at them.

## 1. Sign in

Open <http://127.0.0.1:8741> and sign in as `admin`. After `aq up` the one-time password is in the owner-only file `aq up` named
(`admin-password.txt` in its state folder; `aq up --show-password` prints it once). With a dashboard you started yourself
(`cc-dashboard`) it is printed once on its first start. If you lost it, run `cc-dashboard --reset-admin-password` on the same
machine to get a new one. To choose your own, set `CC_ADMIN_PASSWORD` before starting; default passwords such as `admin`
are refused.

## 2. Make a request

Use your client as normal (for example, ask Claude Code a question). The proxy forwards it to the provider and records
a run.

## 3. Find the run

Open **Runs**. The newest run is yours. Open it to see its steps: what the proxy did to the request (compression,
guard, tool filter) and what the provider returned, with token counts, cost and latency.

## 4. Look around

- **Overview** shows live totals and savings.
- **Quality** shows whether compression preserved what mattered.
- **Guard** shows the rules and what fired.
- **Settings** shows the [instance settings](../reference/settings.md).

Stored text is off by default. By default a run keeps a redacted title and a redacted preview of up to 200 characters,
not the full prompt or reply. See [Privacy modes](../concepts/privacy-modes.md).

## 5. Verify the install

```bash
aq status
aq doctor
```

`aq status` says what `aq up` started and whether it answers; `aq doctor` checks the wiring (a project wired by `aq init`) or
the install (`agentqila doctor --install`).

## Something not showing up?

See [Troubleshooting](../troubleshooting.md).
