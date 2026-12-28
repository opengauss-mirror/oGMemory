"""Shared-space target identity and reuse."""

import pytest

from server.space_rules import digest
from server.space_target_reuse import (
    evidence_fingerprint,
    legacy_plain_topic_digest,
    reusable_target_eligible,
    reuses_target,
    stored_topic_identity,
    stored_topic_matches,
    topic_matches,
)


def test_evidence_fingerprint_sorts_uri_hash_pairs():
    sources = [{'uri': 'b', 'sha256': digest('v2')}, {'uri': 'a', 'sha256': digest('v1')}]
    expected = digest([('a', digest('v1')), ('b', digest('v2'))])
    assert evidence_fingerprint(sources) == expected
    assert evidence_fingerprint(reversed(sources)) == expected
    assert evidence_fingerprint([{'uri': 'b', 'sha256': digest('v3')}, sources[1]]) != expected
    with pytest.raises(KeyError, match='sha256'):
        evidence_fingerprint([{'uri': 'a'}])


def test_stored_topic_identity_distinguishes_empty_and_missing_identity():
    metadata = {'topic': 'pool'}
    item = {'metadata': metadata}
    plan = {'topic_digest': digest('pool')}
    assert stored_topic_identity(item) is None
    assert stored_topic_matches(item, plan) is None
    assert legacy_plain_topic_digest(item) == digest('pool')
    metadata['topic_identity'] = ''
    assert stored_topic_identity(item) == digest('pool')
    assert stored_topic_matches(item, plan) is True
    metadata['topic_identity'] = 'stored'
    assert stored_topic_identity(item) == 'stored'
    assert stored_topic_matches(item, plan) is False
    with pytest.raises(KeyError, match='topic'):
        stored_topic_identity({'metadata': {'topic_identity': ''}})


@pytest.fixture
def target():
    return {'state': 'ACTIVE', 'kind': 'experience', 'rule_rev': 3,
            'evidence_fingerprint': 'hash', 'metadata': {'topic': 'pool'}}


def test_topic_matches_prefers_stored_identity_and_limits_legacy_fallback(target):
    plan = {'topic_digest': digest('pool')}
    assert not topic_matches(target, plan)
    assert topic_matches(target, plan, allow_legacy_plain=True)
    target['metadata']['topic_identity'] = 'stored'
    assert topic_matches(target, {'topic_digest': 'stored'})
    assert not topic_matches(target, plan, allow_legacy_plain=True)
    topic = '[已遮蔽]-pool'
    redacted = {'metadata': {'topic': topic}}
    assert not topic_matches(redacted, {'topic_digest': digest(topic)}, allow_legacy_plain=True)
    assert not topic_matches(redacted, {}, allow_legacy_plain=True)


@pytest.fixture(params=[
    pytest.param(dict(allow_legacy_plain=True, allow_preserve_legacy=True), id='explicit'),
    pytest.param(dict(allow_legacy_plain=False, allow_preserve_legacy=False), id='inferred'),
    pytest.param(dict(allow_legacy_plain=True, allow_preserve_legacy=False), id='inferred-plain'),
])
def reuse_options(request):
    return request.param


def test_reusable_target_requires_matching_revision_evidence_kind_and_state(target, reuse_options):
    target['metadata']['topic_identity'] = digest('pool')
    assert reusable_target_eligible(target, 3, 'hash')
    assert reusable_target_eligible(dict(target, state='RECOMPUTING'), 3, 'hash')
    for change in [{'state': 'RETIRED'}, {'kind': 'skill'}, {'rule_rev': 4}, {'evidence_fingerprint': 'other'}]:
        previous = {**target, **change}
        assert not reusable_target_eligible(previous, 3, 'hash')
        assert not reuses_target({'topic_digest': digest('pool')}, previous, 3, 'hash', **reuse_options)


def test_target_prefers_stored_identity_over_display_topic(target, reuse_options):
    plan = {'topic_digest': digest('pool')}
    assert reuses_target(plan, target, 3, 'hash', **reuse_options) is reuse_options['allow_legacy_plain']
    target['metadata']['topic_identity'] = 'stored'
    assert not reuses_target(dict(plan, preserve_legacy_topic=True), target, 3, 'hash', **reuse_options)
    assert not reuses_target(plan, target, 3, 'hash', **reuse_options)
    assert reuses_target({'topic_digest': 'stored'}, target, 3, 'hash', **reuse_options)


@pytest.mark.parametrize('topic', ['[已遮蔽]-pool', 'pool-[邮箱]'])
def test_redacted_legacy_topic_requires_explicit_preservation(target, topic, reuse_options):
    target['metadata']['topic'] = topic
    assert legacy_plain_topic_digest(target) is None
    assert not reuses_target({'topic_digest': digest(topic)}, target, 3, 'hash', **reuse_options)
    assert not reuses_target({}, target, 3, 'hash', **reuse_options)
    plan = {'preserve_legacy_topic': True}
    assert reuses_target(plan, target, 3, 'hash', **reuse_options) is reuse_options['allow_preserve_legacy']
