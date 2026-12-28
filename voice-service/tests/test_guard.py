from voice_service.speech.guard import (
    backchannel,
    is_repeat_loop,
    only_fillers,
    stray,
    unclear,
    unfinished,
)


def test_listening_noises_are_not_turns():
    assert backchannel("Ha.") and backchannel("Xo‘p, xo'p") and backchannel("ha, rahmat")
    assert backchannel("Alo.") and backchannel("Allo, allo")  # "are you there?"
    assert not backchannel("Soat to'rtda")  # a real answer said over the agent
    assert not backchannel("Ha, narxi qancha?") and not backchannel("")


def test_a_greeting_out_of_nowhere_is_stray():
    assert stray("Assalomu alaykum.") and stray("Va alaykum assalom!") and stray("...")
    assert not stray("Assalomu alaykum, men Aziz, narxini bilmoqchiydim.")
    assert not stray("Rahmat.")
    assert stray("Vaalaykum assalom.") and stray("Valaykum assalom") and stray("Alaykum assalom")


def test_a_pause_mid_sentence_is_unfinished():
    assert unfinished("Ha, savolim shundan iboratki,", stt_punctuates=False)
    assert unfinished("Xo'p, misol uchun", stt_punctuates=False)
    assert unfinished("I was going to say that and", stt_punctuates=False)
    # Without a full stop, only once the STT has shown it punctuates.
    assert unfinished("Qarang, men sizga yigirma beshinchi trakimni", stt_punctuates=True)
    assert not unfinished("Bizda o'n beshta trak bor", stt_punctuates=False)
    assert not unfinished("Men o'zim qilyapman.", stt_punctuates=True)
    assert not unfinished("Qaysi kompaniyadan dedingiz?", stt_punctuates=True)
    assert not unfinished("", stt_punctuates=True)


def test_uzbek_words_in_an_english_call_are_unclear():
    assert unclear("to'qson to'qqiz to'qson.", "en")
    assert unclear("Nine seven ming to'qqiz yuz.", "en")
    assert not unclear("Nine, seven, nine, nine, zero.", "en")
    assert not unclear("I do it i do it for myself.", "en")
    assert not unclear("Yes, I have.", "en")
    assert not unclear("Call me at nine o'clock.", "en")
    # A bilingual caller answering in Uzbek is understood, not re-asked.
    assert not unclear("Yo'q, spell qila olmayman.", "en")


def test_uzbek_call_keeps_uzbek_words():
    assert not unclear("To'qson yetti.", "uz")


def test_repeat_loop():
    loop = "Just so I can have the phone. " * 5
    assert is_repeat_loop(loop)
    assert unclear(loop, "uz")
    assert not is_repeat_loop("Yes. Yes, I have two trucks.")


def test_trailing_off_is_unfinished():
    # ElevenLabs Scribe ends a sentence the caller trails off on with "..." (test call 3,
    # 2026-12-24): a full stop, but not the end of what they had to say.
    assert unfinished("If you want, we can just send you the, um...", stt_punctuates=True)
    assert unfinished("I mean, uh, the, like\u2026", stt_punctuates=True)
    assert unfinished("We have, like", stt_punctuates=False)
    assert unfinished("So it's, er", stt_punctuates=False)
    assert not unfinished("It will take around two days.", stt_punctuates=True)


def test_filler_alone_is_not_an_answer():
    assert only_fillers("So, yeah.") and only_fillers("Um.") and only_fillers("Uh, like, so...")
    assert only_fillers("I mean, you know.")
    assert not only_fillers("Yeah.") and not only_fillers("Okay.")  # a yes is an answer
    assert not only_fillers("The office.") and not only_fillers("Two days.")
    assert not only_fillers("") and not only_fillers("...")


def test_closing_words_need_no_answer_but_a_request_does():
    from voice_service.speech.guard import closing

    for text in ("Goodbye.", "Okay, bye.", "Thanks, you too!", "Thank you, have a great day.",
                 "Alright, take care.", "Mhm, bye-bye."):
        assert closing(text), text
    for text in ("Wait, please don't record this.", "Hold on, one more thing.",
                 "Hello?", "", "...", "Delete that recording.", "No.", "No. No. No.",
                 "No problem, bye."):
        assert not closing(text), text
