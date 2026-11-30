# lb-notion-id-tag

Posts a threaded Slack reply that links each Field Incident Tracker incident to its Notion page, then ticks **Slack link posted?** on the row.

- `post_incident_links.py`: the script (Python standard library only; nothing to install)
- `.github/workflows/post-incident-links.yml`: runs it daily at 01:00 UTC (09:00 SGT), or on demand
- `CLAUDE.md`: the original Claude routine this replaces (same rules)

## What it does

1. Finds tracker rows where *Slack link posted?* is unticked and *Slack Thread* is set, in Incident ID order.
2. Reads the channel and thread timestamp from the Slack Thread link. It skips the row if the channel isn't on the allowed list (`ALLOWED_CHANNELS` at the top of the script) or the thread no longer exists.
3. Posts `🔖 INC-1234 logged in the Field Incident Tracker → <Notion page>` as a reply inside that thread. It never posts a top-level message.
4. Ticks the checkbox only after confirming the reply landed in the thread.
5. Writes a report to the GitHub run summary and appends it to today's row in the run-log database, creating the row if needed.

If a reply can't be confirmed as threaded, the run is marked **failed**, so GitHub emails you to review it.

## One-time setup

### 1. Notion integration
1. Go to <https://www.notion.so/profile/integrations>, then **New integration** (type: Internal).
2. Under **Capabilities**, enable *Read content*, *Update content* and *Insert content*.
3. Copy the **Internal Integration Secret**.
4. Open the **Field Incident Tracker** database, then **•••** → **Connections** → add the integration.
5. Do the same for the **lionsbot-notion-id-tag run log** database.

### 2. Slack app
1. Go to <https://api.slack.com/apps>, then **Create New App** → *From scratch* → choose the LionsBot workspace.
2. Under **OAuth & Permissions** → **Bot Token Scopes**, add:
   - `chat:write`: post the replies
   - `channels:history`: check the thread exists before replying (public channels)
   - `groups:history`: the same, needed only if any of the channels are private
3. **Install to Workspace** and copy the **Bot User OAuth Token** (`xoxb-…`).
4. Invite the bot to each channel: in each one, type `/invite @YourAppName`.
   - #r5-trials-support, #voc-r5-production, #s3-trial-and-deployment-support, #voc-rst-software, #voc-rst-hardware

Replies will appear from the app's name and icon, so give it a clear name such as "Incident Tracker".

### 3. GitHub secrets
In this repo, go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Name | Value |
|------|-------|
| `NOTION_TOKEN` | the Notion integration secret |
| `SLACK_TOKEN` | the `xoxb-…` bot token |

### 4. Test, then switch over
1. **Actions** → *Post incident links to Slack* → **Run workflow**, with *Dry run* ticked (the default). The run summary lists what it *would* post, and nothing is written anywhere.
2. When that looks right, run it again with *Dry run* unticked. To clear a large backlog gradually, set *Max replies* (e.g. `20`) and repeat.
3. **Turn off the Claude scheduled routine** so the two don't run side by side.

## Changing things

| To change | Edit |
|-----------|------|
| Allowed channels | `ALLOWED_CHANNELS` in `post_incident_links.py` |
| Message text | `MESSAGE_TEMPLATE` in `post_incident_links.py` |
| Schedule | `cron` in the workflow file (UTC) |
| Per-run cap for scheduled runs | add a repository **variable** `MAX_POSTS` |

## Run locally

```bash
export NOTION_TOKEN=... SLACK_TOKEN=...
DRY_RUN=1 python3 post_incident_links.py
```
