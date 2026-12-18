from docs.agent_ab import opportunity as op
from docs.agent_ab.trial_targets import Event


def test_missing_worktree_requires_explicit_mapping_and_preserves_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(op, '_lines', {})
    old, checkout = tmp_path / 'old', tmp_path / 'current'
    checkout.mkdir()
    (checkout / 'a.py').write_text('x\n' * 310)
    monkeypatch.setattr(op, 'WORKTREE_MAP', {old: checkout})
    source = str(old / 'a.py')
    seq = [Event('read', 0, (str(checkout / 'a.py'),)), Event('raw_read', 1, (source,), span=0)]
    c = op.classify(seq, 300)
    assert c['wide_mapped_turns'] == c['wide_fallback_turns'] == 1
    assert c['wide_read_before_other_file'] == 1
    assert not c['wide_same_file_read_before']
    assert op.line_count(str(tmp_path / 'old2/a.py')) == (None, None)
    monkeypatch.setattr(op, 'FALLBACK', False)
    assert op.classify(seq, 300)['unknown_length_turns'] == 1


def test_read_without_confirmed_long_is_not_necessarily_read_only(tmp_path):
    seq = [Event('read', 0)]
    assert op.classify(seq, 300)['read_without_any_raw_turns'] == 1
    seq.append(Event('raw_read', 1, ('file.md',)))
    assert op.classify(seq, 300)['read_without_long_other_raw_turns'] == 1
    seq.append(Event('raw_read', 2, (str(tmp_path / 'missing.py'),)))
    c = op.classify(seq, 300)
    assert c['read_without_long_unknown_length_turns'] == 1
    assert not c['read_without_any_raw_turns']
