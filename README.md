# StayFinder: a serverless hotel booking chatbot (Claude + AWS Lambda)

StayFinder is a chatbot that books holiday stays through ordinary conversation. Claude decides which tools to call, the tools read and write real data in DynamoDB and fetch live data from public APIs, and everything runs serverless on AWS.

> "Find me an entire apartment in Barcelona for 4 guests under 200 EUR with a rating above 4.8"
> → searches 600 real listings, compares them, checks availability, books, changes dates, cancels.

| Search and recommend | Book (after explicit confirmation) | Change a booking |
|---|---|---|
| ![search](docs/search.jpg) | ![booking](docs/booking.jpg) | ![change dates](docs/change-dates.jpg) |

Every reply shows a 🔧 line listing the tools Claude called. Expand it to see each tool's input and output, so you can watch the agent work.

## What it can do

| Category | Tools | Backed by |
|---|---|---|
| **Read** | `list_cities`, `search_hotels` (price, rating, guests, room type, neighbourhood, amenity, sort), `get_hotel_details`, `check_availability`, `list_bookings` | DynamoDB |
| **Write** | `create_booking`, `change_booking_dates`, `cancel_booking` | DynamoDB |
| **Fetch live data** | `get_weather_forecast`, `get_public_holidays` | Open-Meteo, Nager.Date (free, no keys) |
| **Suggest** | Claude chains the tools above, e.g. "warm break in Bangkok in April, pool, avoid public holidays" | |

## Architecture

```
Browser (plain HTML/JS)
   │  HTTPS
   ▼
Lambda Function URL ──► stayfinder-chat  (Python 3.12)
                          ├── Claude Sonnet 4.6 on Amazon Bedrock (tool use loop)
                          ├── DynamoDB: hotels · bookings · sessions
                          └── Open-Meteo / Nager.Date
```

- **One Lambda, no API Gateway.** `GET /` serves the chat page, `POST /chat` runs a turn, and `POST /reset` clears a session.
- **Agent loop** ([lambda_function.py](backend/lambda_function.py)): the user's message is sent to Claude with the 10 tool schemas. Each `tool_use` block is executed and its `tool_result` sent back, until Claude gives a final answer (at most 8 rounds per turn).
- **Server-side memory:** each session's full message history, including tool calls, is stored in DynamoDB. That's how follow-ups like "book the second one" or "move it to next week" resolve. History is trimmed only at user-turn boundaries, so `tool_use`/`tool_result` pairs are never split.
- **The tools enforce the rules,** not the prompt: date overlap checks, minimum nights, guest capacity, and email ownership before a cancel or change. A failed tool returns `is_error` and Claude explains the problem to the user instead of crashing.
- **Safe writes:** the system prompt makes Claude restate the details and get a clear "yes" before any booking, change or cancellation.

## Data

[`data/hotels.json`](data/hotels.json) holds 600 real listings: the 150 most-reviewed in each of Lisbon, Barcelona, Amsterdam and Bangkok. They're built from [Inside Airbnb](https://insideairbnb.com/get-the-data/) (CC BY 4.0) by [`scripts/prepare_data.py`](scripts/prepare_data.py). The script cleans the HTML out of descriptions and **strips emails, phone numbers and links that hosts put in free text**. Prices are per night in local currency (EUR or THB). Bookings are demo data.

## Project layout

```
backend/
  lambda_function.py   HTTP routing, Claude tool-use loop, session history
  tools.py             10 tools + their JSON schemas
  index.html           the whole frontend (~100 lines, no framework)
scripts/
  prepare_data.py      raw Inside Airbnb dumps -> data/hotels.json
  deploy.py            idempotent deploy: tables, IAM role, Lambda, Function URL
data/hotels.json       cleaned catalogue (seeded into DynamoDB)
```

## Deploy it yourself

You need an AWS account with Bedrock access to Claude Sonnet 4.6, plus the AWS CLI configured. The region is set in `scripts/deploy.py` (`ap-south-1` by default).

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install boto3 "anthropic[bedrock]>=1,<2"
.venv\Scripts\python scripts\deploy.py        # prints the chat URL
```

`deploy.py` is safe to re-run. Pass `--skip-seed` to update only the code. To rebuild the catalogue, download a city's `listings.csv.gz` from Inside Airbnb into `data/raw/<city>.csv.gz` and run `scripts\prepare_data.py`.

**Why the SDK is pinned to `<2`:** SDK 2.x sends API version `2026-10-21`, which Bedrock accepts only for Claude 4.7 and later. If you deploy with a newer model, set `MODEL_ID` and move to `anthropic[bedrock]>=2`.

## Limitations (it's a demo)

- **No authentication:** the Function URL is public, and bookings are tied to whatever email is typed in. A production version would add Amazon Cognito and tie bookings to the signed-in user.
- **Full table scans** for search and bookings. That's fine for 600 items; a real catalogue would use GSIs or OpenSearch.
- **Sessions never expire:** a production version would add a DynamoDB TTL.

**Clean up:** delete the Lambda `stayfinder-chat`, the IAM role `stayfinder-lambda-role` and the tables `stayfinder-hotels`, `stayfinder-bookings` and `stayfinder-sessions`.
