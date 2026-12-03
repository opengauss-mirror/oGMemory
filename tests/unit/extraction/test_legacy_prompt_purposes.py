"""Native extraction must retain the purpose boundary of pre-rollback templates."""

from copy import deepcopy
from unittest.mock import Mock

import pytest
import yaml

from core.models import RequestContext
from extraction.assembly_contract import AssemblyContract
from extraction.extraction_react_loop import ExtractionReActLoop
from extraction.prompts import PromptManager


@pytest.fixture(params=["extraction", "extraction_graph"])
def legacy_manager(tmp_path, request):
    template = request.param
    data = deepcopy(PromptManager().load(template))
    # Reproduce the component/purpose format shipped before PR #511. The
    # batch instruction is from the previous form_memory_task block.
    data["assembly_purposes"] = ["native", "memory_generation"]
    for section in ("system_prompt", "examples", "lazy_tools_instruction"):
        blocks = data[section]
        if isinstance(blocks, str):
            blocks = [{"id": "observation_tools", "purposes": ["native"], "text": blocks}]
        else:
            blocks[0]["purposes"] = ["native"]
        blocks.extend([
            {"id": "shared_purpose", "purposes": ["native", "memory_generation"],
             "text": "SHARED PURPOSE\n"},
            {"id": "unlabelled", "text": "UNLABELLED\n"},
            {"id": "form_memory_task", "purposes": ["memory_generation"],
             "text": "Form all remaining source-supported memory operations in this batch.\n"},
        ])
        data[section] = blocks
    (tmp_path / f"{template}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    return PromptManager(tmp_path), template


@pytest.mark.parametrize("categories", [None, frozenset({"entity"})], ids=["full", "scoped"])
@pytest.mark.parametrize("section", ["system_prompt", "examples", "lazy_tools_instruction"])
def test_legacy_template_keeps_native_and_unlabelled_blocks(legacy_manager, section, categories):
    manager, template = legacy_manager
    manager.validate_assembly_template(template)
    variables = {"session_summary": "Saved reference"}
    rendered = manager.render(template, section, categories=categories, **variables)
    original = PromptManager().render(template, section, categories=categories, **variables)
    assert rendered == original + "SHARED PURPOSE\nUNLABELLED\n"


@pytest.mark.parametrize("scope", ["full", "scoped"])
def test_native_lazy_model_receives_no_generation_only_instructions(legacy_manager, scope):
    manager, template = legacy_manager
    registry = Mock()
    registry.list_enabled.return_value = []
    llm = Mock()
    llm.complete_with_tools_messages.return_value = ([], "[]")
    loop = ExtractionReActLoop(
        llm=llm, fs=Mock(), registry=registry, uri_resolver=Mock(),
        prompt_manager=manager, activation_enabled=template == "extraction_graph",
    )
    result = loop.run(
        "Hello.", RequestContext("acme", "alice", "assistant", "session", "trace"),
        assembly_contract=AssemblyContract(frozenset({"entity"}), (), "lazy", scope),
    )
    assert result.completed
    messages = llm.complete_with_tools_messages.call_args.kwargs["messages"]
    system = messages[0]["content"]
    assert "Form all remaining source-supported memory operations in this batch." not in system
    assert "Available Tools" in system
    assert system.count("SHARED PURPOSE") == 3
    assert system.count("UNLABELLED") == 3
