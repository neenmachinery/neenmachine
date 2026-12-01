from unittest.mock import Mock
from weakref import ref

import pytest
from nm_svc_tts import model
from nm_svc_tts.app import MAX_TEXT, SynthesisRequest
from pydantic import ValidationError


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"text": ""}, "text"),
        ({"text": " \n\t"}, "text"),
        ({"text": "x" * (MAX_TEXT + 1)}, "text"),
        ({"voice": "unknown"}, "voice"),
    ],
)
def test_rejects_invalid_synthesis_input(overrides, field):
    data = {"text": "Hello", "voice": "af_heart"} | overrides
    with pytest.raises(ValidationError) as failure:
        SynthesisRequest.model_validate(data)
    assert failure.value.errors()[0]["loc"] == (field,)


def test_idle_timer_releases_model_and_next_request_reloads(monkeypatch):
    timers = []
    models = []

    def timer(seconds, expire):
        assert seconds == 600
        scheduled = Mock(expire=expire)
        timers.append(scheduled)
        return scheduled

    def load():
        fake = Mock(return_value=b"audio")
        models.append(ref(fake))
        return fake

    # The normal release collects the upstream model's reference cycles.
    release = Mock(side_effect=model.gc.collect)
    monkeypatch.setattr(model, "Timer", timer)
    engine = model.Synthesizer(600, load=load, release=release)
    args = ("Hello", "af_heart", 1.0, "wav")
    try:
        assert not engine.loaded
        assert not models
        assert engine.synthesize(*args) == b"audio"
        assert engine.loaded
        timers[0].start.assert_called_once()
        engine.synthesize(*args)
        assert len(models) == 1
        timers[0].cancel.assert_called_once()
        # A canceled callback may already have started on a separate thread.
        timers[0].expire()
        assert engine.loaded
        release.assert_not_called()
        timers[1].expire()
        assert not engine.loaded
        assert models[0]() is None
        release.assert_called_once()
        engine.synthesize(*args)
        assert len(models) == 2
        assert engine.loaded
    finally:
        engine.close()
    assert not engine.loaded
    assert models[1]() is None
    timers[2].cancel.assert_called_once()
    assert release.call_count == 2
