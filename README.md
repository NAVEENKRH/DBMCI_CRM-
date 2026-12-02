# DBMCI Inside Sales CRM

A CRM built for DBMCI's inside sales team. It takes in leads from the Google Sheet every morning, removes duplicates and shares them out fairly. It keeps every call's history, puts callbacks and follow-ups into each agent's Google Calendar, and uses Claude (AI) to turn rough call notes into clean updates and show the manager what leads keep saying.

Built for the AI-CHA showcase, entirely through conversation with Claude.

---

## What it does

**Lead intake: every day at 10:00 AM IST, plus a "Pull now" button**
- Reads the two tabs of the *AI-Cha Lead sheet*: **Performance Marketing** (tab gid `0`) and **Page Landing** (tab gid `954242281`). The columns are `DATE | Name | MAIL ID | NUMBER | YOA`.
- Cleans up every phone number (`+91 98450 12873` becomes `9845012873`). Rows that aren't valid Indian mobile numbers go to **Import issues** instead of becoming leads.
- Each sheet row is processed **once, ever**, so pulling again never creates duplicates.
- New leads are shared **round robin**: Naveen → Siva → Sathish → … The order carries over to the next day. The manager can take someone out of the rotation, for example when they're on leave.

**Duplicate rules: when a number comes in again**

| The existing lead is… | What happens |
|---|---|
| Untouched | No new lead. The new source and date are added, and the enquiry count goes up |
| Interested or Callback | No new lead and no reassignment. The **owner gets an email** and the lead shows a "Repeat enquiry" badge |
| DNP, Not Interested, Buy Later, Closed, Lost | The **same lead is reopened**: it goes back to Untouched and to the next agent in the round robin. Its full history is kept |
| Other (wrong number etc.) | Skipped |

The same number appearing in both tabs becomes one lead with both sources shown.

**Stages:** Untouched · DNP · Interested (qualified, in follow-up) · Callback (not qualified yet, asked to be called back) · Not Interested · Buy Later · Closed (converted) · Lost · Other.

**Who can do what**
- **Manager** and **Operations** have full access: edit any lead, reassign (one at a time or in bulk), delete, manage the team, Pull now, settings and AI Insights.
- **Agents** see every lead but can only change their own. The server enforces this on every action, not just by hiding buttons.

**Daily work (Leads screen)**
- Saved views with counts: My leads · Today's leads · Follow-ups · Callbacks · Overdue · Repeat enquiries · All leads. You can add filters for stage, source, enquiry date and search.
- **Copy dial list**: copies every lead in the current view as `Name - 9876543210`, one per line, ready to paste into the *Speed Dialer* Android app.
- **Quick update mode**: after a calling session, set each lead's outcome in one or two clicks per row.
- **Add to my Google Calendar** (optional, per lead): the agent gets a calendar invite for the callback or follow-up, with Google's normal pop-up reminder. The event moves if the time changes and is removed if the lead is closed, unticked or reassigned. A reassigned lead's event goes to the new owner.

**AI (Claude)**
1. **AI fill**: type a rough remark such as *"busy in OPD, call tomorrow after 4, fee is high"* and press AI fill (or Ctrl+Enter). It suggests stage = Callback, time = tomorrow 4:00 PM, a calendar reminder, a clean remark and the tag `fees`. Nothing is saved until the agent presses Save.
2. **Ask the CRM** (manager): questions in plain English, such as "Who has the most overdue follow-ups?". The answers come from real database queries through safe, read-only functions. The AI never writes SQL.
3. **Objections & patterns**: the top objections with counts, example remarks and suggested talking points, why leads were lost, and leads at risk. You can generate it on demand, and it's also made automatically every evening at 7 PM.

Phone numbers and email addresses are **never sent to the AI**.

**Demo mode** (Settings): masks every phone number and email on screen for screen-sharing (`98XXX XX873`). Copy buttons still copy the real number.

---

## Deploying on Render (step by step)

1. **Make the sheet readable.** In Google Sheets: Share → General access → *Anyone with the link* → **Viewer**.
2. **Create a Gmail app password** for the account that will send calendar invites and alerts. Use the manager's `@dbmci.one` account, *not* an agent's own account, because Google doesn't add invites you send to yourself.
   1. Turn on 2-Step Verification: myaccount.google.com → Security → 2-Step Verification.
   2. Go to myaccount.google.com/apppasswords, create one named "DBMCI CRM", and copy the 16 letters.
3. **Get a Claude API key**: console.anthropic.com → Settings → Billing (add about $10 of credit) → API keys → Create key. It starts with `sk-ant-`.
4. **Deploy:** in Render, choose **New → Blueprint**, pick this GitHub repo, and click **Apply**. This creates:
   - the website (Starter plan)
   - the database (Basic-256mb)
   - two scheduled jobs: the 10 AM sheet sync and the 7 PM AI summary

   Everything runs in Singapore.
5. **Add the secrets:** in Render → **Environment Groups → dbmci-crm-env**, add:
   - `ANTHROPIC_API_KEY`: your Claude key
   - `SMTP_USER`: the sending Gmail address
   - `SMTP_APP_PASSWORD`: the 16-letter app password
   - `APP_BASE_URL`: the site's address, e.g. `https://dbmci-crm.onrender.com`. It's used for links in emails.
   - `DEMO_NUMBERS` (optional): colleagues' numbers for the live dial demo, separated by commas

   Then redeploy the web service.
6. **Create the four accounts:** open the `dbmci-crm` web service → **Shell**, and run:
   ```
   flask --app wsgi seed
   ```
   It prints a one-time password for each person. Share each one privately. Everyone sets their own password the first time they sign in.
7. **First sync:** sign in as Manager or Naveen and go to **Sync → Pull now**. The roughly 500 leads already in the sheet come in and are shared round robin. Check **Import issues** for bad numbers.

### Useful commands (Render Shell)
| Command | What it does |
|---|---|
| `flask --app wsgi seed` | Creates the team accounts. Accounts that already exist are skipped |
| `flask --app wsgi sync` | Same as Pull now |
| `flask --app wsgi seed-demo --numbers 98xxxxxxxx,97xxxxxxxx` | Adds up to 5 leads labelled "DEMO –" with colleagues' numbers for the live dialer demo |
| `flask --app wsgi clear-demo` | Deletes the demo leads |
| `flask --app wsgi ai-summary` | Makes the objection summary now |

### Costs
Render's Starter web service, Basic-256mb Postgres and two cron jobs come to roughly $15 a month, billed by the second. Claude API use is pay-as-you-go and small for a 4-person team.

---

## For developers

- Python 3.12, Flask 3, SQLAlchemy 2 + Alembic (`migrations/`), PostgreSQL, Jinja + htmx, plain CSS (`crm/static/app.css`).
- All times are stored in UTC and shown and typed in IST.
- Run the app locally:
  ```
  pip install -r requirements-dev.txt
  cp .env.example .env   # set DATABASE_URL
  flask --app wsgi db upgrade && flask --app wsgi seed && flask --app wsgi run
  ```
- Run the tests: `pytest`. They use a separate `crm_test` database (`TEST_DATABASE_URL`), which they wipe. They cover phone clean-up, every duplicate and re-entry rule, round robin, permissions on every route, calendar invites, the closing email, the dial list, demo masking, and the AI features against a fake Claude.
- Main code:
  - `crm/sync.py`: intake and duplicate rules
  - `crm/lead_service.py`: lead updates and permissions
  - `crm/gcal.py`: calendar invites
  - `crm/ai.py`: Claude features
  - `crm/leads.py`: the leads screens
