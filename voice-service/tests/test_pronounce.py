from voice_service.speech.pronounce import for_tts


def test_aqsh_is_sent_as_one_word_with_its_suffix():
    assert (
        for_tts("Biz AQShdagi va AQSH kompaniyalari", "uz") == "Biz Akshdagi va Aksh kompaniyalari"
    )
    assert for_tts("aqshning", "uz") == "Akshning"
    assert for_tts("AQSh", "en") == "AQSh"  # only Uzbek is changed


def test_rahmatli_is_never_spoken():
    assert for_tts("Rahmatli, Aleks. Demak", "uz") == "Rahmat, Aleks. Demak"
    assert for_tts("rahmatli", "uz") == "rahmat"
    assert for_tts("Rahmat, katta rahmat", "uz") == "Rahmat, katta rahmat"


def test_aka_is_joined_to_the_name():
    assert for_tts("Aziz aka, nechta trak bor?", "uz") == "Azizaka, nechta trak bor?"
    assert for_tts("Rahmat, O'tkir aka.", "uz") == "Rahmat, O'tkiraka."
    assert for_tts("rahmat aka", "uz") == "rahmat aka"  # only after a name
    assert for_tts("Aziz akasi", "uz") == "Aziz akasi"
    assert for_tts("Aziz aka", "en") == "Aziz aka"
