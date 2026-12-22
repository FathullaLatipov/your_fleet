from voice_service.prompts import TECH_ERROR, line_for, opening_line, repeat_line, system_prompt


def test_opening_line_per_language():
    uz = opening_line("WolfCity", None)
    assert uz.startswith("Assalomu alaykum! WolfCity") and "qo'ng'iroq yoziladi" in uz
    assert opening_line("WolfCity", "John", "en").startswith("Hi John, it's WolfCity")
    assert "recorded" in opening_line("WolfCity", None, "en")
    assert opening_line("WolfCity", None, "ru").startswith("Здравствуйте, это WolfCity")


def test_unknown_language_falls_back_to_uzbek():
    assert line_for(TECH_ERROR, "de") == TECH_ERROR["uz"]
    assert repeat_line("de", 0) == repeat_line("uz", 0)


def test_repeat_line_varies():
    assert repeat_line("en", 0) != repeat_line("en", 1)
    assert repeat_line("en", 3) == repeat_line("en", 0)


def test_system_prompt_language_directive():
    assert "qo'ng'iroq ingliz tilida" in system_prompt("WolfCity", "en")
    assert "qo'ng'iroq ingliz tilida" not in system_prompt("WolfCity", "uz")


def test_call_language_env(monkeypatch):
    from voice_service.config import Settings

    monkeypatch.setenv("LANGUAGE", "en_US:en")  # set by gettext shells; must be ignored
    assert Settings(_env_file=None).language == "uz"
    monkeypatch.setenv("CALL_LANGUAGE", "en")
    assert Settings(_env_file=None).language == "en"


def test_for_language(monkeypatch):
    from voice_service.config import Settings

    base = Settings(_env_file=None)
    assert base.for_language(None) is base
    assert base.for_language("en").language == "en"
    assert base.language == "uz"


def test_prompt_never_promises_a_live_transfer():
    from voice_service.brain import TOOLS

    prompt = system_prompt("WolfCity")
    assert "ulay olmaysan" in prompt and "o'zi qo'ng'iroq qiladi" in prompt
    transfer = next(t for t in TOOLS if t["name"] == "transfer_to_human")
    assert "no live transfer" in transfer["description"]


def test_the_prompt_knows_today_only_when_given():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from voice_service.prompts import today_text

    now = datetime(2026, 10, 19, 13, 30, tzinfo=ZoneInfo("America/Chicago"))
    assert today_text(now) == "2026-10-19, dushanba, 13:30"
    assert "2026-10-19, dushanba" in system_prompt("WolfCity", today=today_text(now))
    assert "YYYY-MM-DD" not in system_prompt("WolfCity")


def test_prompt_explains_before_offering_the_group():
    assert "taklifni to'xtat" in system_prompt("WolfCity")
    assert "bir gap\nbilan eslat" in system_prompt("WolfCity", memory="Avval gaplashgan.")


def test_prompt_states_list_prices_and_lead_source():
    prompt = system_prompt("WolfCity")
    assert "150 dollar" in prompt and "200 dollar" in prompt and "Chegirma" in prompt
    assert "25 dollar" not in prompt
    assert "so'rov qoldirgan ekansiz" in opening_line("WolfCity", None)


def test_the_recording_notice_is_said_only_when_asked_for():
    plain = opening_line("WolfCity", "Majid Kabilov", "uz", recording_notice=False)
    assert plain == (
        "Assalomu alaykum Majid! WolfCity kompaniyasidan. "
        "Accounting bo'yicha so'rov qoldirgan ekansiz, gaplashsak bo'ladimi?"
    )
    assert "recorded" not in opening_line("WolfCity", None, "en", recording_notice=False)
    assert "qo'ng'iroq yoziladi" in opening_line("WolfCity", "Majid", "uz", follow_up=True)
    assert "recorded" in opening_line("WolfCity", None, "en", follow_up=True)
