import pytest

from providers.unified_config import OgMemConfig

FLAGS = ("feedback_observation", "utility_reranking", "step_hints", "memory_confidence", "content_revision")


@pytest.mark.parametrize("flag", FLAGS)
def test_feedback_flags_are_independent_and_yaml_precedes_environment(tmp_path, monkeypatch, flag):
    path = tmp_path / "config.yaml"
    for name in FLAGS:
        monkeypatch.delenv(f"OGMEM_{name.upper()}_ENABLED", raising=False)
    assert not any(getattr(OgMemConfig.load(str(path)), name + "_enabled") for name in FLAGS)
    monkeypatch.setenv(f"OGMEM_{flag.upper()}_ENABLED", "true")
    config = OgMemConfig.load(str(path))
    assert [name for name in FLAGS if getattr(config, name + "_enabled")] == [flag]
    path.write_text(f"memory_evolution:\n  {flag}_enabled: false\n")
    assert not getattr(OgMemConfig.load(str(path)), flag + "_enabled")
    path.write_text(f"memory_evolution:\n  {flag}_enabled: true\n")
    monkeypatch.delenv(f"OGMEM_{flag.upper()}_ENABLED")
    assert getattr(OgMemConfig.load(str(path)), flag + "_enabled")
