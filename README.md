# Claude usage dashboard

I use Claude Code every day and had no idea what was costing me the most. So I built this: a bit like Spotify Wrapped, but for my Claude usage, and I can open it any day of the year.

It records every Claude Code chat, works out what it cost, and shows it on four simple screens. I use it to see what's expensive, change how I work, and check if the change helped.

![Overview screen](docs/screens/overview.png)

> Everything you see here is made-up sample data.

## Try it

You need Node 22. No account, no database, no keys.

```bash
cd web
npm install
npm run demo
```

Then open http://127.0.0.1:5173.

## The four screens

**Overview:** what this week cost, day by day, and how it compares to the week before.

**Spending:** where the money went, by project, environment, model or type of chat.

![Spending screen](docs/screens/spending.png)

**Chats:** some of my chats plan the work and start other chats to build it. This shows what each of those really cost, and if my changes made them cheaper.

![Chats screen](docs/screens/chats.png)

**Size:** how big my chats get before Claude has to compact them, so I know when to start a fresh one.

![Size screen](docs/screens/size.png)

It works on a phone too:

<img src="docs/screens/phone-overview.png" width="260" alt="Overview on a phone"> <img src="docs/screens/phone-chats.png" width="260" alt="Chats on a phone">

## How it works

```mermaid
flowchart LR
  A[Claude Code] -->|hook after every turn| B[Python hook]
  B -->|secrets removed| C[Ingest function]
  C --> D[(Postgres)]
  D --> E[Dashboard]
  D --> F[Weekly report by Claude] --> E
```

1. A small Python hook runs after every turn. It counts the tokens, strips anything that looks like a password or key, and sends the rest. If I'm offline, it waits and sends later.
2. A Supabase Edge Function checks the data, strips secrets a second time, ignores duplicates and prices every request.
3. Postgres views do the maths. Row Level Security means only the owner can read anything.
4. The dashboard is plain TypeScript with hand-drawn SVG charts. No framework, no chart library.
5. Once a week, Claude reads the numbers and writes a short note about what changed.

The costs are what the usage would be worth at API prices, not what I pay for my plan.

## Built with

TypeScript, Vite, Supabase (Postgres, Edge Functions on Deno, Auth, Storage), Python and Cloudflare Pages. I planned it and built it with Claude Code.

## Where things are

| Folder | What's in it |
|---|---|
| `web/` | The dashboard, and the sample data in `src/demo.ts` |
| `hook/` | The Claude Code hook, its installer, and a script that sends old chats |
| `supabase/` | Database migrations, the two Edge Functions, and their tests |
| `docs/` | How the [data is sent](docs/ingest-contract.md) and what [each number counts](docs/metrics.md) |
| `insights/` | The prompt for the weekly report |

## Tests

```bash
cd web && npm test                          # dashboard
python3 -m unittest discover -s hook/tests  # hook (from the main folder)
supabase start && supabase test db          # database, needs Docker
./scripts/test-ingest.sh                    # Edge Functions, needs Docker and Deno
```

<details>
<summary><b>Use it with your own Claude Code</b></summary>

1. Create a Supabase project, then run `supabase link`, `supabase db push` and `supabase functions deploy ingest`.
2. Turn off sign-ups in Supabase Auth, create your own user, and add its id to `private.app_owner`. That's what makes the data yours only.
3. Get a key for your laptop: `DB_URL=<your database url> deno run --config deno.json --allow-net --allow-env scripts/issue-key.ts laptop`
4. Install the hook and paste the key when it waits: `python3 hook/install.py --key-stdin --endpoint https://<your-project-ref>.supabase.co/functions/v1/ingest`
5. Copy `web/.env.example` to `web/.env.local`, fill in your project's URL and publishable key, and run `npm run dev`.

To host it, put your project ref in `web/public/_headers` and deploy `web/` to Cloudflare Pages (build `npm run build`, output `dist`).

For the weekly report, deploy the `insights` function too, issue a key called `insights`, and schedule the prompt in `insights/weekly-prompt.md`.

</details>
