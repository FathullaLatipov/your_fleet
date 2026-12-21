# voice-service

YourFleet AI shop-calling voice service. Vendored conversation core from `call-agent`
(brain, prompts, speech, `PhoneCall`); RingCentral edge, shop-quote tools, intake API and
result callback are added in later tasks.

    pip install -e ".[dev]"
    python -m pytest -q   # keyless; no network
