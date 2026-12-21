"""Phase 1 driver AI shop-calling: data model, discovery, mock engine,
ranking, orchestrator. Real call engine (RingCentral) is Phase 2."""


# ---------------------------------------------------------------- Task 1: model + config

def test_shop_call_settings_default_off():
    from app.config import Settings
    s = Settings()
    assert s.shop_call_enabled is False
    assert s.shop_call_engine == "mock"
    assert s.shop_call_max_shops == 5


def test_workordercall_table_and_quote_columns_exist():
    from app.models import Base, WorkOrderCall, WorkOrderCallStatus, WorkOrderQuote

    assert WorkOrderCallStatus.QUEUED.value == "queued"
    assert "work_order_calls" in Base.metadata.tables

    call_cols = set(WorkOrderCall.__table__.columns.keys())
    for c in ("id", "work_order_id", "business_id", "phone", "engine", "status",
              "started_at", "ended_at", "duration_s", "transcript", "outcome",
              "llm_usd", "tts_chars", "created_at"):
        assert c in call_cols, c

    quote_cols = set(WorkOrderQuote.__table__.columns.keys())
    for c in ("eta_minutes", "distance_mi", "work_order_call_id", "rank"):
        assert c in quote_cols, c
