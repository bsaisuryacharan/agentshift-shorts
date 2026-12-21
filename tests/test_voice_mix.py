from pathlib import Path

from app import voice


def test_sfx_volume_normalizes_model_output():
    assert voice._sfx_volume('medium') == 0.6
    assert voice._sfx_volume('low') == 0.3
    assert voice._sfx_volume('0.8') == 0.8
    assert voice._sfx_volume(float('nan')) == 0.6
    assert voice._sfx_volume(float('inf')) == 0.6
    assert voice._sfx_volume('invalid') == 0.6
    assert voice._sfx_volume(-5) == 0.0
    assert voice._sfx_volume(5) == 1.0


def test_mix_accepts_medium_and_ignores_malformed_optional_cues(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(voice, '_sfx', lambda out: out)
    monkeypatch.setattr(voice, '_correct_loudness', lambda _: None)
    calls = []
    monkeypatch.setattr(voice, '_ff', lambda *args: calls.append(args))
    spec = {'beats': [{'key': 'hook', 'sfx': [['look', 'whoosh', 'medium'], ['bad'], ['look', 'unknown', 1], ['look', 'ding', 'nan'], None]}]}
    timing = {'segments': [{'key': 'hook', 'start': 0, 'words': [{'w': 'look', 's': 0.2}]}]}
    assert voice.mix(spec, timing, tmp_path, 5.0) == tmp_path / 'mix.wav'
    args = calls[0]
    filters = args[args.index('-filter_complex') + 1]
    assert 'volume=medium' not in filters
    assert filters.count('volume=0.6,adelay=200|200') == 2
    assert 'unknown.wav' not in ' '.join(args)
