"""Catch transcripts that are more likely STT errors than what the caller said."""

import re

# VoiceLab's model leans Uzbek even with language=en, worst on spoken digits
# ("nine nine zero" came back as "to'qson to'qqiz to'qson"). Only number words
# count: a real Uzbek reply from a bilingual caller must reach the model.
_A = "['ʻ‘]"
_UZBEK_NUMBERS = re.compile(
    rf"\b(bir|ikki|uch|to{_A}rt|besh|olti|yetti|sakkiz|to{_A}qqiz|o{_A}n|yigirma|"
    rf"o{_A}ttiz|qirq|ellik|oltmish|yetmish|sakson|to{_A}qson|yuz|ming)\b",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"[^.!?]+[.!?]*")


def is_repeat_loop(text: str, times: int = 3) -> bool:
    """The same sentence `times` or more times in a row: a known STT hallucination."""
    sentences = [s.strip().lower().rstrip(".!?") for s in _SENTENCE.findall(text) if s.strip()]
    run = 1
    for prev, cur in zip(sentences, sentences[1:], strict=False):
        run = run + 1 if cur and cur == prev else 1
        if run >= times:
            return True
    return False


# A caller who stops on one of these has paused mid-thought ("Ha, savolim shundan
# iboratki,", "Xo'p, misol uchun,"), not finished.
_CONTINUES = re.compile(
    r"(?:[,;:\-–—]|\b(?:ki|va|lekin|ammo|biroq|chunki|uchun|bilan|agar|yoki|ya.ni|masalan"
    r"|keyin|qarang|and|but|or|so|because|if|the|a|to|of|with|um|uh|er|erm|like))$",
    re.IGNORECASE,
)
# ...or trails off: ElevenLabs Scribe writes "the, um..." for a caller who stopped
# mid-thought (test call 3, 2026-12-24), a full stop that does not end the turn.
_TRAILS_OFF = re.compile(r"(?:\.{2,}|…)$")
_TERMINAL = re.compile(r"[.!?…]$")


def ends_sentence(text: str) -> bool:
    return bool(_TERMINAL.search(text.strip()))


def unfinished(text: str, stt_punctuates: bool) -> bool:
    """The caller paused but has more to say.

    A trailing comma or connective word always counts. A missing full stop counts
    only once this call's STT has shown it punctuates: then "men sizga yigirma
    beshinchi trakimni" without one is cut off, not a complete answer.
    """
    text = text.strip()
    if not text:
        return False
    if _CONTINUES.search(text) or _TRAILS_OFF.search(text):
        return True
    return stt_punctuates and not ends_sentence(text)


_APOSTROPHES = str.maketrans({"ʻ": "'", "’": "'", "‘": "'", "`": "'"})
_WORDS = re.compile(r"[\w'-]+")
# Said over the agent to show the caller is listening; it isn't a turn of its own.
# "Alo" over the agent means "are you there?": the agent talking is the answer, and
# stopping it for that cut its line twice on a test call.
_ACKS = {
    "ha", "xo'p", "xop", "mhm", "mm", "aha", "albatta", "tushundim", "to'g'ri", "rahmat",
    "alo", "allo", "alyo", "halo", "hello",
    "ok", "okay", "yes", "yeah", "yep", "right", "sure", "uh-huh",
}  # fmt: skip
# A greeting on its own in the middle of a call: VoiceLab hears one in noise.
_GREETING = re.compile(
    # "Vaalaykum assalom", "Valaykum", "Alaykum assalom": STT joins and drops letters.
    r"^(?:assalomu?\s+alaykum|(?:va\s*|v)?a?laykum(?:\s+(?:as+)?salom)?|salom|hello|hi|hey)"
    r"[\W_]*$",
    re.IGNORECASE,
)


# An answering machine's prompt, not a person: carriers' and phones' own wording.
_VOICEMAIL = re.compile(
    r"voice ?mail|mailbox|at the tone|after the (?:tone|beep)|record your message"
    r"|leave (?:a|your) (?:brief )?message|automated voice messaging"
    r"|(?:person|party) you(?:'re| are) (?:trying to reach|calling)"
    r"|\b(?:is|are) (?:currently )?(?:not available|unavailable)\b"
    # A company's phone menu ("For dispatch, dial 1"): the agent can't press keys.
    r"|\b(?:press|dial)\s+(?:\d|one|two|three|four|five|six|seven|eight|nine|zero|star|pound)\b"
    r"|\bextension\b|\b(?:may|might|will) be (?:monitored|recorded)\b"
    r"|ovozli pochta|xabar qoldiring|signaldan keyin"
    r"|оставьте (?:ваше )?сообщение|после (?:звукового )?сигнала|голосов\w* почт",
    re.IGNORECASE,
)


def voicemail(text: str) -> bool:
    """ "The call has been forwarded to voicemail…": a machine answered, not the lead.

    An English prompt heard by the Uzbek STT comes out garbled ("to'rt is not
    available"), and its beeps as one word over and over ("bir, bir, bir, bir…"):
    no person says the same word six times running."""
    if _VOICEMAIL.search(text):
        return True
    said, run = words(text), 1
    for prev, cur in zip(said, said[1:], strict=False):
        run = run + 1 if cur == prev else 1
        if run >= 6:
            return True
    return False


def words(text: str) -> list[str]:
    return _WORDS.findall(text.lower().translate(_APOSTROPHES))


# Sounds a caller makes while still finding the words ("So, yeah.", "Um, like..."):
# answering them talked over a shop hand who had not got to the point yet.
_FILLERS = {
    "uh", "um", "er", "erm", "hmm", "mm", "like", "so", "well", "oh", "yeah",
    "i", "mean", "you", "know",
}  # fmt: skip


def only_fillers(text: str) -> bool:
    """ "So, yeah.", "Um, like...": nothing said yet. A lone "Yeah." is a yes, not this."""
    said = words(text)
    return bool(said) and all(w in _FILLERS for w in said) and not backchannel(text)


def backchannel(text: str) -> bool:
    """ "Ha", "xo'p", "ha, rahmat": the caller is listening, not asking for a reply."""
    said = words(text)
    return 0 < len(said) <= 3 and all(w in _ACKS for w in said)


# What a shop says while the agent says goodbye: nothing in it needs an answer. Anything
# else over the goodbye ("Wait, don't record this") goes to the model. No "no": it can be
# a refusal ("No. No. No.").
_CLOSINGS = {
    "bye", "bye-bye", "goodbye", "good", "thanks", "thank", "you", "too", "have", "a",
    "nice", "great", "day", "one", "night", "evening", "weekend", "take", "care", "see",
    "ya", "later", "cheers", "alright", "all", "right", "ok", "okay", "sure",
    "problem", "you're", "welcome", "appreciate", "it", "same", "to", "likewise", "yes",
    "yeah", "yep", "mhm", "uh-huh", "talk", "soon", "will", "do", "then", "rahmat", "xayr",
}  # fmt: skip


def closing(text: str) -> bool:
    """ "Okay, bye.", "Thanks, you too!": a goodbye, not something to answer."""
    said = words(text)
    return bool(said) and all(w in _CLOSINGS for w in said)


def stray(text: str) -> bool:
    """Nothing to answer mid-call: no words at all, or a greeting out of nowhere."""
    return not words(text) or bool(_GREETING.match(text.strip()))


def unclear(text: str, language: str) -> bool:
    """True when the agent should ask the caller to repeat rather than trust the text."""
    if is_repeat_loop(text):
        return True
    return language != "uz" and bool(_UZBEK_NUMBERS.search(text))
