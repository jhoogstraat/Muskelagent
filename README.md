# Muskelagent – Kitchen Agent

An MCP server that turns Claude (or ChatGPT/Gemini) into a kitchen assistant: it plans meals, builds the
shopping list from current supermarket offers, tracks the pantry with best-before dates, books purchases and
cooking, plans leftovers, enforces allergies, and keeps household supplies (toilet paper, dish soap, toothpaste …)
stocked on a learned rhythm. You only talk to your agent; the server does every
calculation and tells the agent what to do next.

Design: the specification “Kitchen Agent – Systemdesign”; decisions and deviations in
[docs/DECISIONS.md](docs/DECISIONS.md).

## Everyday use

Talk normally. Examples:

| You say | What happens |
| --- | --- |
| „Plan mir die nächsten 5 Abende, viel Protein, max. 50 €“ | Draft plan using pantry and leftovers first, offers, budget; you approve with „passt“ |
| „Dienstag lieber vegetarisch“, „nur ein Laden“ | Plan revised; shopping list recalculated |
| „Was muss ich bei Lidl holen?“ | List by store and aisle, packs, prices, offers |
| „War einkaufen, alles außer Feta“ | Everything booked into the pantry; asks about a replacement for Feta |
| „Curry gekocht, zwei Portionen übrig“ | Ingredients deducted, leftovers stored and planned next |
| „Samstag essen wir auswärts“ | Meal skipped, reserved food freed, unneeded items taken off the list |
| „Was muss bald weg?“ / „Hähnchen eingefroren“ | Pantry by expiry / moved to the freezer with a new date |
| „Klopapier ist fast alle“, „Zahnpasta hab ich mitgenommen“ | Household supplies: on the list right away / restock rhythm learned |
| „Wie lange reicht das Spülmittel noch?“ | Estimated from how fast you use it; due supplies join the next shopping trip by themselves |
| „Ich vertrage keine Laktose“, „kein Aldi mehr“ | Saved as hard rules / store preferences |
| „Sonntag 4 Portionen Curry für Mo–Do Mittag vorkochen“ | Batch-cooking plan: buys ingredients once, links Meal-Prep lot automatically |
| „Importier das Rezept von chefkoch.de/…“ | Parses schema.org JSON-LD (ingredients, servings, times, macros) and saves it |
| „Scan Barcode 4311501641234“ | OpenFoodFacts lookup for exact per-100g macros, pack size, and allergens |
| „Mach das rückgängig“ | Last change undone |

## Tools & Resources (MCP)

20 intent tools: `get_kitchen_status` (entry point with guide), `plan_meals`, `revise_plan`, `confirm_plan`,
`get_shopping_list`, `update_shopping_list`, `record_purchase`, `record_cooking`, `skip_meal`, `get_pantry`,
`update_pantry`, `find_recipes`, `save_recipe`, `import_recipe`, `lookup_product`, `manage_household`,
`find_offers`, `get_insights`, `get_proactive_digest`, `undo_last_action`. Every answer is an envelope with
`summary`, `data`, `next_actions`, `ask_user`, `warnings`.

5 live JSON MCP Resources: `kitchen://status`, `kitchen://shopping-list`, `kitchen://pantry/expiring`,
`kitchen://plan/current`, `kitchen://digest`.

Proactive HTTP endpoint: `GET /digest` (and `GET /api/digest`, supporting Bearer token, secret URL prefix, or
OAuth 2.1 access token) returns structured expiry, thaw, meal, restock, and offer alerts plus a ready-to-send
Telegram / Home Assistant `message`.

## Run

```bash
uv sync                                   # once
.venv/bin/python -m kitchen.server        # stdio (default)
KITCHEN_TOKEN=… .venv/bin/python -m kitchen.server --transport http --host 0.0.0.0   # Streamable HTTP on :8000/mcp
```

- Database: `~/.local/share/muskelagent/kitchen.sqlite3` (`--db` / `KITCHEN_DB`).
- **Public / Family & Friends Multi-Tenancy (MCP OAuth 2.1)**:
  - Set `KITCHEN_ISSUER_URL=https://kitchen.<your-domain>` (with `KITCHEN_TENANTS_DIR=/data/households`).
  - **Invite-only (family & friends, default)**: set `KITCHEN_INVITE_CODE=<code1>,<code2>` or mint one-time invites anytime without restarting via `python -m kitchen.auth create-invite --note "Mama"`.
  - **Open public server**: set `KITCHEN_PUBLIC_SIGNUP=1` (capped by `KITCHEN_MAX_HOUSEHOLDS`, default 500, with per-IP rate limiting).
  - Users add `https://kitchen.<your-domain>/mcp` in ChatGPT or claude.ai with **OAuth**, sign in or create their own household in the login popup, and get an isolated SQLite DB (`<house>.sqlite3`) while sharing one `offers.sqlite3` cache.
  - Static secret-URL tokens (`KITCHEN_TOKEN` / `KITCHEN_TENANTS`) and stdio `--household <name>` remain supported when `KITCHEN_ISSUER_URL` is unset.
- Offers: fetched from Muskelmarkt in the background once a day using gzip compression and HTTP conditional GET (`ETag` / `Last-Modified`); `--offers file.json` seeds the cache, `--no-refresh` disables fetching.
- The old command line `python3 offer_mcp_server.py --offers …` still works (it re-launches with `.venv`), so the existing tunnel profile keeps running. `mise run tunnel:configure` updates it to the new command.
- Claude Desktop / Claude Code (stdio):

```json
{"mcpServers": {"kitchen": {"command": "/absolute/path/.venv/bin/python", "args": ["/absolute/path/offer_mcp_server.py"]}}}
```

- Container (Raspberry Pi or any host): `docker compose up -d` or `podman compose up -d` (`.env` with `KITCHEN_TOKEN`;
  `KITCHEN_HOST_PORT` if 8000 is taken; `--profile tunnel` plus `TUNNEL_TOKEN` for Cloudflare).
- Public access via cloudflared: route a hostname to the container's port 8000. ChatGPT and claude.ai connectors only
  offer OAuth or no authentication, so add the connector with URL `https://<host>/<KITCHEN_TOKEN>/mcp` and
  "No authentication"; the secret in the path is the key. Clients that can send headers may use `Authorization: Bearer`.

## Tests

End-to-end only.

```bash
uv run ty check kitchen  # static type check
mise run test            # 42 e2e scenarios over MCP (stdio + HTTP), pinned to a fixture week
mise run test:agent      # Claude itself plays a week from plain German sentences; transcript in tests/agent/last-run.md
```

## Offer extractor

`muskelmarkt_extractor.py` converts the offer cards on [MuskelMarkt](https://www.muskelmarkt.de/app1.php)
(Aldi, Edeka, Kaufland, Lidl, Netto, Penny, Rewe, …) into versioned JSON. The server runs it daily; you can
also run it by hand (`mise run offers:refresh`). Pack sizes come from the title or price ÷ unit price.
