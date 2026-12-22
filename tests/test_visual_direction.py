from datetime import UTC, datetime
import cv2
import numpy as np
from app import auto, footage, insights, mechanisms, qa_v2


def test_animation_and_tracking():
    a = mechanisms.bearing(0)
    b = mechanisms.bearing(.3)
    assert a.shape == (960, 540, 3)
    assert np.mean(cv2.absdiff(a,b)) > 5
    assert mechanisms.cutaway('unrelated', None) is None


def test_recycled_picture_different_filename(tmp_path):
    for name in ['a.png','b.png']:
        cv2.imwrite(str(tmp_path / name), np.full((50,50),100,np.uint8))
    plan = {'shots':[{'img':'a.png'}, {'img':'b.png'}]}
    assert 'variety' in qa_v2.source_checks(plan,tmp_path)
    plan['shots'][1]['video'] = 'vid/real.mp4'
    assert not qa_v2.source_checks(plan,tmp_path)


def test_freshness():
    assert not insights.fresh_channel({'period':'2001-01-01..2001-01-31'})
    assert insights.fresh_channel({'period':'start..'+datetime.now(UTC).date().isoformat()})


def test_free_clip_search_from_photo_and_budget(tmp_path,monkeypatch):
    monkeypatch.setattr(footage,'fetch_stock',lambda q,d: {'id':q})
    beats = [{'key':str(i),'photo':f'waterfall {i}'} for i in range(8)]
    got = footage.ensure({'beats':beats},tmp_path)
    assert len(got) == 4 and '0' in got and '7' in got


def test_weak_visuals_cannot_auto_publish(tmp_path,monkeypatch):
    (tmp_path/'sheet.jpg').write_bytes(b'x')
    scores = dict(hook=9, visual_quality=9, accuracy=9, originality=9, policy=10, visual_variety=5, polish=9, hierarchy=9, consistency=9, payoff=9)
    monkeypatch.setattr(auto,'ask',lambda *a,**kw: ({'scores':scores},'vision'))
    review = auto.judge(tmp_path,{'beats':[], 'sources':{}},'writer')
    assert not review['approved'] and 'visual_variety' in review['fixes'][0]


def test_generic_subject_feedback_overrides_high_average(tmp_path,monkeypatch):
    (tmp_path/'sheet.jpg').write_bytes(b'x')
    scores = dict(hook=9, visual_quality=9, accuracy=9, originality=9, policy=10, visual_variety=9, polish=9, hierarchy=9, consistency=9, payoff=9)
    for issue in [{'visual_mismatches':['b2: incorrect species']}, {'fixes':['change the generic microscopic stock to an exact micrograph']}]:
        monkeypatch.setattr(auto,'ask',lambda *a,**kw: ({'scores':scores,**issue},'vision'))
        assert not auto.judge(tmp_path,{'beats':[], 'sources':{}},'writer')['approved']


def test_missing_motion_requires_explanation(tmp_path,monkeypatch):
    from app import produce
    import json
    spec = tmp_path/'draft.json'
    spec.write_text(json.dumps({'id':'demo','beats':[{'key':'hook','hud':[]}]}))
    monkeypatch.setattr(produce.stills,'ensure',lambda *a: [])
    monkeypatch.setattr(footage,'ensure',lambda *a: {})
    assert 'visual_proof' in produce.run(spec,tmp_path)['checks']
