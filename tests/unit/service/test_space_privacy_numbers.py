"""Number boundary tests for team-memory redaction."""
import pytest

from server.space_privacy import redact_text


@pytest.mark.parametrize('raw,expected', [
    ('+86-138 0013 8000', '[手机号]'),
    ('86 139-1234-5678', '[手机号]'),
    ('A13800138000Z', 'A[手机号]Z'),
    ('913800138000', '913800138000'),
    ('138001380009', '138001380009'),
    ('11010520001231009X', '[身份证号]'),
    ('证件11010520001231009X。', '证件[身份证号]。'),
    ('A11010520001231009X', 'A11010520001231009X'),
    ('11010520001231009XZ', '11010520001231009XZ'),
])
def test_number_boundaries_via_redact_text(raw, expected):
    assert redact_text(raw) == expected
