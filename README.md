# Voice Agents

Two parts of one system, both demonstrated on demo insurance and lending clients:

- **The agent loop** (most of this repo): an always-on controller for outbound voice agents, run in a
  closed-loop simulator. For every workflow it watches the calls, decides what to improve, gets the client's
  permission, applies the change, checks it worked, and records why. Nothing changes on a client's agent
  without passing governance.
- **The AI receptionist** ([below](#ai-receptionist-demo)): a single inbound voice agent that answers calls,
  looks answers up in the business's own information, books, and hands off to a person. Rules make every
  decision; a small local open model only words the replies.

The receptionist is the agent on the call; the agent loop is the layer that improves agents like it over time.

Design and results: [docs/DESIGN.md](docs/DESIGN.md) · Runbook: [docs/CONTROLLER.md](docs/CONTROLLER.md) ·
Simulator contract: [docs/SIMULATOR.md](docs/SIMULATOR.md) · Visual overview: [outcome-loop.html](outcome-loop.html)

## How it works, end to end

```
 ┌──────────────────────────────── SIMULATOR (the outside world) ────────────────────────────────┐
 │  leads · dialler · people who pick up or not · client approvers · supervisors · prompt checks │
 └──────▲───────────────────┬──────────────────────────────▲───────────────────────────▲─────────┘
        │ advance clock     │ call events                  │ change requests           │ validation
        │                   ▼                              │                           │
 ┌──────┴──────────────────────────────── CONTROLLER ─────┴───────────────────────────┴─────────┐
 │                                                                                               │
 │  1. INGEST      save new events + read position in one transaction (crash-safe)               │
 │        ▼                                                                                      │
 │  2. REACT       supervisor edited something? respect it; new prompt? safety-check it now      │
 │        ▼                                                                                      │
 │  3. APPLY       any request approved? apply it within its 2-hour window                       │
 │        ▼                                                                                      │
 │  4. THINK       four planners propose changes:                                                │
 │                   call time   → call each age group in its best hours        (pickup)         │
 │                   caller ID   → move off bad numbers, spread load            (pickup)         │
 │                   experiments → test welcome/voice, promote, roll back       (engagement)     │
 │                   incidents   → detect hallucination, validate a fix         (safety)         │
 │        ▼                                                                                      │
 │  5. GOVERN      bundle into one change per workflow:                                          │
 │                   operational + policy allows → auto-apply                                    │
 │                   customer-facing             → one approval request, in approver hours       │
 │        ▼                                                                                      │
 │  6. ADVANCE     move time 15–60 min, then repeat from 1 until the scenario ends               │
 │                                                                                               │
 │  every event, decision, request and result → one SQLite file (the audit trail)               │
 └───────────────────────────────────────────────────────────────────────────────────────────────┘
```

## Run it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m sim serve --scenario scenarios/public_01_dev.yaml --run-dir runs/mine01 --force &
./run.sh http://127.0.0.1:8700          # runs until the scenario finishes
```

Run a whole scenario and score it against a no-agent baseline: `scripts/run_scenario.sh scenarios/public_02_incidents.yaml`.
Run the tests: `.venv/bin/python -m pytest -q tests`. Run the crash test: `scripts/crash_test.sh scenarios/public_02_incidents.yaml`.

## Live demo

```bash
.venv/bin/python scripts/live_demo.py      # opens http://127.0.0.1:8711/__live
```

Runs the incidents scenario in slow motion (the controller is unchanged; a small proxy holds each clock tick)
with a browser dashboard: what the agent is doing right now, its five-step loop, one card per client, a
plain-language decision diary, a short intro walkthrough, and a "See the data" view showing the scenario input,
the hidden truth the agent has to discover, the raw call records it receives and every request it sends.

## AI receptionist demo

```bash
.venv/bin/python scripts/receptionist_demo.py      # opens http://127.0.0.1:8720
```

A voice agent for a demo insurance agency, in the browser. Every caller turn goes listen → understand →
look up → act → check and reply, and the page shows each step. Four dummy callers (a booking, a claim
question, someone pushing for a price, an upset caller who wants a person) replay with no microphone, or
you can talk to it yourself. Rules decide the actions (book, callback, hand to a person) and block any
price; a small local open model ([Ollama](https://ollama.com), `ollama pull qwen2.5:3b`) handles
anything the rules don't recognise and words the replies, with a fact check on its wording. Without
Ollama it runs on the scripted brain alone. Voices come from [Kokoro](https://github.com/thewh1teagle/kokoro-onnx),
an open-source speech model that runs locally (`.venv/bin/pip install kokoro-onnx`, then
`scripts/receptionist_demo.py --get-voice` once to download ~120 MB); without it the browser's voices are used.
Each word appears on screen as it is spoken, and as it is recognised when you use the microphone (Chrome).
Deep links: `#play=booking&mute`, `#how`, `#how&slide=3`, `#kb`.

## Results vs doing nothing

| Scenario | Leads concluded | Harmful changes |
|---|---|---|
| public_01_dev | +14.8% | 0 of 19 |
| public_02_incidents | +30.6% (bad prompt fixed in 150 min) | 0 of 31 |
| public_03_load (12 workflows) | +19.2% at ~31 s per simulated day | 0 of 54 |

**Stack:** Python 3, numpy, httpx, SQLite (WAL). One process, no extra services.
