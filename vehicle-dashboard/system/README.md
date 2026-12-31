# DMV Vehicle Radar system

Research needs judgment, so Claude does it. Publishing must never be forgotten, so a program does it.

```mermaid
flowchart TD
  A[6:00 AM scan in Claude] --> B[CarGurus, Craigslist, dealer sites, lease offers]
  B --> C[One findings file]
  C --> D[radar.py: check, build, single commit, push, read back]
  D --> E[Report, dashboard and data on GitHub]
  A --> F[Notion tracker and Saturday page]
  G[GitHub Actions safety net, often starts hours late] -->|only if today is missing| E
  E --> H[8:00 AM email task reads GitHub only]
  H --> I[One briefing or one delay notice]
```

## Daily order
1. Limited Highlander and RAV4 search, then `publish` with `"stage": "partial"`.
2. Wider search, then `publish` with `"stage": "final"`. A final report is never replaced by a partial or poorer one.
3. Browser sites, then `publish` a second `"stage": "final"` if they added anything.
4. Notion tracker and Saturday page.
5. At 8:00 AM a separate task runs `email`, checks Sent mail for today's subject, and sends once.

## Commands
Run from a clean clone of this repository. Python 3.9 or newer, no packages to install.

| Task | Command |
|---|---|
| Validate findings | `python3 vehicle-dashboard/system/radar.py check --findings FILE` |
| Publish | `python3 vehicle-dashboard/system/radar.py publish --findings FILE --repo .` |
| Is today live? | `python3 vehicle-dashboard/system/radar.py verify --repo .` |
| Preview the email, sends nothing | `python3 vehicle-dashboard/system/radar.py email --repo .` |
| Run the tests | `python3 -m unittest discover -s vehicle-dashboard/system/tests` |

`vehicle-dashboard/data/YYYY-MM-DD.json` holds each day's findings and is the best example of the format. Limits, blocked sellers and paths are in `config.json`.

## Findings format, schema 2
Set `"schema": 2` at the top level to use the full rules. Files without it are checked by the older rules only.

- **Every vehicle** also needs `body`, `transmission`, `drivetrain`, `cargo` (High, Medium, Low, Unknown), `heated` (Yes, No, Unknown), `certification` and `title`. Write Unknown when a fact was not found. Optional: `fuel`, `crosscheck`, `target`, `otd`.
- **`status`** is `verified_live`, `search_lead`, `archived` or `inaccessible`. A vehicle dropped since the last publish, sold or rejected after opening, goes in the top-level `removed` list as `{"label", "evidence"}`. A later final report with fewer vehicles is refused unless `removed` accounts for them.
- **`"approved": true`** marks a recommendation, at most three per tier. It needs a listing opened today, a score, a fee-inclusive `total`, `why`, `risks` and `inspect`. All others appear as supplementary leads.
- **`best5`** may hold only approved vehicles, and must include an approved Tier 3 vehicle when there is one.
- **Saturday stops** need a listing opened today, a named seller and an `address`, unless marked `"optional": true`.
- **`leases`** need `kind`, `takeover` or `new`. A qualifying one also needs `dc_eligible`, `miles_away` and `effective`, plus `months`, `warranty` and `lessor_approved` for a takeover, or `expires` for a new lease.

## What the program refuses to publish
Over-budget vehicles, blocked sellers, duplicate VINs or links, scores on unverified leads, a Best 5 entry without a total price, more than one Subaru in the Best 5, listings marked live but not seen today, invalid dashboard data, email addresses, keys, and any change to the page outside its data block.

## Troubleshooting
| Symptom | What to do |
|---|---|
| Dashboard says "Status report, scan not completed" | The scan did not publish. Open the scan task's last run in Claude, then run it again. |
| `git push failed` | The task has lost write access to this repository. Reconnect GitHub in Claude. |
| `"result": "skipped"` | Normal. A richer or later report is already live. |
| Delay email but the dashboard looks right | The report file is missing. Run `verify`, then `publish` again. |
| Bad data published | Revert that commit on GitHub. Reports are never deleted. |
| Page is old but the files are right | GitHub Pages is still building. Check the repository's Actions tab. |

No credentials belong in this repository. It is public.
