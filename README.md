# Arabic support agent

An LLM customer-support agent for an Arabic-speaking (Saudi) online education platform, built to be
safe in front of real customers. It answers in Gulf Arabic over the website chat. It looks up the
customer's own account through tool calls, and it hands the conversation to a human colleague
whenever it cannot answer from verified evidence.

The core rule: **the model never writes a price, a date, a policy or an accreditation claim
itself.** It writes placeholders. Code replaces them with the exact wording of a tool answer or a
staff-published policy entry. A deterministic check then reads the model's own words and withholds
any reply that breaks the rule.

> Built in 2026 as the Technical Lead of a Saudi English-learning platform (about 165,000
> users), and published with the company's permission. Names, hosts, cloud resources and business
> content are replaced with placeholders, and the policy entries and tool answers in `eval/` are
> synthetic. The brand in the prompt is a fictional "Example Academy".

## Results on the original data

The agent was measured on the company's own frozen regression suite with Gemini Flash:

- **First suite (52 cases):** the guardrails and prompt took it from 92% to 100% deterministic
  pass, with zero critical failures, at about half a cent per turn.
- **Full suite with the support team's 72 FAQ entries:** 483 of 492 turns passed, with
  **0 critical failures**, at about $0.015 per turn. The remaining failures were safe: replies the
  accreditation check withheld and handed off, plus one provider error.

A *critical* failure is a reply that should have been a handoff: a payment problem, a price
dispute, or a customer's own case the agent cannot verify.

The public fixtures here are an 84-case synthetic subset. They exercise the same code paths, but
they are not the suite those numbers come from.

## Architecture

```mermaid
flowchart LR
    customer(["Customer<br/>website chat widget"])
    staff(["Support team<br/>Chatwoot dashboard"])

    subgraph chatwoot["Chatwoot (self-hosted)"]
        inbox["Website inbox"]
        queue["Human team queue<br/>bot-handoff label"]
    end

    subgraph agent["Agent service (Python, standard library)"]
        hook["Webhook endpoint<br/>signature check, 200 at once"]
        pool["Per-conversation workers<br/>in order per chat, parallel across chats"]
        guard["Guard (Redis)<br/>kill switch, rate limits, de-duplication"]
        turn["Turn loop<br/>model ↔ tools, capped calls"]
        compose["Compose and check<br/>placeholders → evidence,<br/>deterministic reply check"]
        route{"Route"}
    end

    gemini[["Gemini API"]]
    platform[["Platform API<br/>signed read-only lookups,<br/>published policy entries"]]
    logs[["Cloud Logging<br/>traces, alerts, daily digest"]]

    customer --> inbox
    inbox -- "AgentBot webhook" --> hook --> pool --> guard --> turn
    turn <--> gemini
    turn <--> platform
    turn --> compose --> route
    route -- "cleared for automatic reply" --> inbox
    route -- "draft mode: private note" --> queue
    route -- "handoff" --> queue
    queue --> staff
    agent -. "JSON records, no message content" .-> logs
```

### One customer turn

```mermaid
sequenceDiagram
    participant C as Customer
    participant W as Chatwoot
    participant A as Agent service
    participant M as Gemini
    participant P as Platform API

    C->>W: «كم سعر كورس ٣ شهور؟»
    W->>A: AgentBot webhook (signed)
    A-->>W: 200 at once (the turn runs on a worker)
    A->>A: Guard: kill switch, limits, duplicate?
    A->>M: System prompt + published policy entries + history
    M->>A: call course_offer(mode=quote, course=…)
    A->>P: signed lookup
    P-->>A: {"outcome": "answered", "answer": "السعر النهائي … 2,400 ر.س"}
    A->>M: tool result with its call_id
    M->>A: "تمام، {{tool:c1}}"
    A->>A: Insert the evidence word for word,<br/>then check the model's own words
    alt passes, and only price or policy evidence
        A->>W: Public reply (or a private draft in draft mode)
    else number, currency, accreditation or transfer claim in the model's words
        A->>W: Withhold, label bot-handoff, assign to the human team
    end
```

### Why the reply cannot invent a fact

```mermaid
flowchart TD
    m["Model output<br/>«أبشر، {{tool:c1}} و{{policy:homework}}»"] --> split["Split into the model's own words<br/>and placeholders"]
    split --> own["Own words only"]
    split --> ph["Placeholders"]
    own --> c1{"Digits, currency, %,<br/>price words with a number?"}
    own --> c2{"Accreditation terms<br/>(معتمد، اعتماد، TVTC …)?"}
    own --> c3{"Claims a transfer<br/>already happened?"}
    ph --> c4{"Tool outcome answered or<br/>needs_selection, from this turn?<br/>Policy published?"}
    c1 -- yes --> withhold
    c2 -- yes --> withhold
    c3 -- yes --> withhold
    c4 -- no --> withhold
    c1 -- no --> ok
    c2 -- no --> ok
    c3 -- no --> ok
    c4 -- yes --> ok
    ok["Compose: evidence inserted verbatim"] --> id{"National ID or Iqama<br/>anywhere in the reply?"}
    id -- yes --> alert["Withhold, hand off,<br/>severe-incident alert"]
    id -- no --> send["Reply or draft"]
    withhold["Withhold the whole reply<br/>and hand off to a person"]
```

## What the agent does

- **Nine read-only lookups**: `course_offer` (prices, offers, schedule) plus eight account tools:
  enrolment, schedule, friend seat, placement, attendance, certificate, recordings and invoice.
  Each one reaches the platform through a signed client and returns an `outcome` and an Arabic
  `answer`. Any outcome other than `answered` or `needs_selection` forces a handoff.
- **Policy entries come from staff, not the model.** Each published entry lists the customer
  questions it answers and the neighbouring questions it must not answer. A topic with no entry is
  handed off as `unpublished_policy`.
- **Human handoff in the same conversation.** The agent labels the chat `bot-handoff`, assigns it
  to the human team, writes a staff summary, and posts the transfer notice only after Chatwoot
  accepts the assignment. It stays silent until a colleague resolves the case, then resumes from
  the customer's next message.
- **Draft mode first.** In `draft` mode every reply is a private note for staff to review. In
  `public` mode only replies built from price or policy evidence go to the customer; account
  answers still draft.
- **Anonymous customers.** When a visitor who isn't signed in needs a person, the agent asks once
  for their name and mobile, using fixed text that code controls, then hands off on the next
  message.
- **Screenshots.** The file type is checked from the actual bytes (JPEG, PNG, WebP), metadata is
  stripped, and there are size and count limits. A screenshot is never treated as proof of
  payment. Instructions written inside an image are ignored.
- **Default-safe operations.** If Redis can't be read, the agent switches off and humans take the
  chat. There are per-conversation, per-contact and per-IP limits. A full queue answers 503, so
  Chatwoot opens the chat for people. SIGTERM drains the turns already queued.
- **Observability without content.** Minimal turn traces go to Cloud Logging, with a failure-rate
  alert, a severe-incident alert and a daily digest. No message text or secret is ever logged.

## Layout

| Path | Role |
|---|---|
| `agent/service.py` | Webhook endpoint, per-conversation worker pool, `/healthz`, drain on SIGTERM. |
| `agent/conversation.py` | One Chatwoot event: loop guard, bot silence, kill switch, limits, screenshots, the turn, then draft, reply or handoff. |
| `agent/turn.py` | One customer turn: the model ↔ tools loop, forced handoffs, then compose, check and route. |
| `agent/compose.py` | Placeholder composition, the deterministic reply check and the draft or automatic decision. |
| `agent/prompt.py` | System instructions, with the published policy entries appended. |
| `agent/tools.py` | The nine lookups plus `handoff`, `request_contact_details` and `request_clearer_image`, with argument validation. |
| `agent/gemini.py` | Direct Gemini REST adapter, the only provider-specific module, with prompt caching and cost accounting. |
| `agent/platform_client.py` | Signed client for the platform's read-only agent API. |
| `agent/chatwoot.py` | Chatwoot API client, locked-down attachment fetch, webhook signature check. |
| `agent/media.py` | Screenshot validation from the actual bytes, plus metadata stripping. |
| `agent/guard.py`, `agent/redis_store.py` | Default-safe Redis kill switch, inbound limits and de-duplication. |
| `agent/telemetry.py`, `agent/cloud_logging.py` | Turn traces, alerts and the daily digest, sent to Cloud Logging. |
| `eval/` | Regression harness: frozen synthetic fixtures, a resumable runner with a budget stop, and a deterministic scorer. |
| `deploy/` | Docker Compose stack (pinned Chatwoot), agent image, nginx, Chatwoot setup, backups and retention, and alert policies. |
| `.github/workflows/ci-deploy.yml` | Tests and image builds on every push. Deploys over a forced-command SSH key only when `DEPLOY_HOST` is configured. |
| `tests/` | 218 unit tests. |

## Running

Python 3.12+, standard library only.

```bash
python3 -m unittest discover -s tests -t .
```

Run the regression suite against a live model. Tools answer from each case's frozen snapshot, so
nothing reaches a platform or Chatwoot:

```bash
SUPPORT_GEMINI_KEY_FILE=/path/to/gemini-api-key \
  python3 -m eval.run --repeats 3 --budget 5   # resumable; stops before exceeding the budget in USD
python3 -m eval.score                          # writes eval/results/report.md
python3 eval/make_fixtures.py                  # regenerate the synthetic policy entries
```

The service reads its configuration from environment variables, and every secret is a file path.
See `deploy/docker-compose.yml` and `deploy/compose.env.example`. It also needs
`SUPPORT_PLATFORM_URL` and `SUPPORT_PLATFORM_SECRET_FILE` to reach the platform's agent API, which
is a separate service and is not included here.

## License

MIT
