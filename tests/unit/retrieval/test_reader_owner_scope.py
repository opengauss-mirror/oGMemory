# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Owner checks before scalar and batch retrieval reach storage."""

from unittest.mock import Mock

import pytest

from core.errors import AccessDeniedError
from core.models import ContextNode, RequestContext
from retrieval.context_reader import ContextReader

PERSONAL = "ctx://T/users/Lin/memories/preferences/report"
TEAM = "ctx://T/agents/shared/memories/patterns/report"
VISIBLE = ("user:Lin", "agent:shared")


@pytest.mark.parametrize(("backend", "agent", "visible", "allow_team"), [
    ("agfs", "", (), False),
    ("agfs", "", VISIBLE, False),
    ("sql", "", (), False),
    ("sql", "", ("user:Lin",), False),
    ("sql", "", VISIBLE, True),
    ("sql", "shared", (), True),
    ("sql", "shared", ("user:Lin",), False),
    ("agfs", "shared", VISIBLE, True),
])
def test_reader_keeps_personal_and_agent_owners_separate(backend, agent, visible, allow_team):
    ctx = RequestContext("T", "Lin", agent, "session", "trace", visible_owner_spaces=visible)
    fs = Mock(dreaming_enabled=False)
    fs.exists.return_value = True
    reader = ContextReader(fs, storage_backend=backend)

    assert reader.is_visible(PERSONAL, ctx)
    assert reader.is_visible(TEAM, ctx) is allow_team
    denied = [
        "ctx://T/users/Zhou/memories/preferences/report",
        "ctx://U/users/Lin/memories/preferences/report",
        "ctx://T/agents/shared-other/memories/patterns/report",
    ]
    if not allow_team:
        denied.append(TEAM)
    for uri in denied:
        with pytest.raises(AccessDeniedError):
            reader.read(uri, ctx)
        with pytest.raises(AccessDeniedError):
            reader.read_authorized(uri, ctx)
    fs.read_node.assert_not_called()


@pytest.mark.parametrize("visible", [(), VISIBLE])
def test_sql_batch_only_loads_visible_owners(visible):
    ctx = RequestContext("T", "Lin", "", "session", "trace", visible_owner_spaces=visible)
    fs = Mock(dreaming_enabled=False)
    reader = ContextReader(fs, storage_backend="sql")
    personal = ContextNode(PERSONAL, "MEMORY", "preference", 1, "user:Lin", "", "", "notes")
    team = ContextNode(TEAM, "MEMORY", "pattern", 1, "agent:shared", "", "", "guide")
    nodes = {PERSONAL: personal, TEAM: team}
    expected = [PERSONAL, TEAM] if visible else [PERSONAL]
    fs.active_uris = Mock(side_effect=lambda uris, ctx: set(uris))
    fs.read_nodes.side_effect = lambda uris, ctx: {uri: nodes[uri] for uri in uris}

    assert reader.visible_uris([PERSONAL, TEAM], ctx) == set(expected)
    fs.active_uris.assert_called_once_with(expected, ctx)
    results = reader.read_many([(PERSONAL, None), (TEAM, None)], ctx)
    fs.read_nodes.assert_called_once_with(expected, ctx)
    assert results[PERSONAL, None].owner_space == "user:Lin"
    if visible:
        assert results[TEAM, None].owner_space == "agent:shared"
    else:
        assert isinstance(results[TEAM, None], AccessDeniedError)


def test_agfs_sql_catalog_search_respects_current_agent_grants():
    fs = Mock(spec=["exists", "_can_read_visible_agent"], dreaming_enabled=False)
    fs._can_read_visible_agent = Mock(return_value=True)
    fs.exists.return_value = True
    reader = ContextReader(fs, storage_backend="agfs")
    ctx = RequestContext("T", "Lin", "", "session", "trace", visible_owner_spaces=VISIBLE)

    assert reader.is_visible(TEAM, ctx)
    fs.exists.assert_called_once_with(TEAM, ctx)
    fs.exists.reset_mock()
    for uri in (
        "ctx://T/agents/shared-other/memories/patterns/report",
        "ctx://U/agents/shared/memories/patterns/report",
        "ctx://T/users/Zhou/memories/preferences/report",
    ):
        assert not reader.is_visible(uri, ctx)
    # Reuse the reader after scope narrowing or revocation.
    for agent, visible in (("other", VISIBLE), ("", ("user:Lin",)), ("", ())):
        narrowed = RequestContext("T", "Lin", agent, "session", "trace", visible_owner_spaces=visible)
        assert not reader.is_visible(TEAM, narrowed)
    fs._can_read_visible_agent.assert_called_once_with(TEAM, ctx)
    fs._can_read_visible_agent.return_value = False
    assert not reader.is_visible(TEAM, ctx)
    fs.exists.assert_not_called()


@pytest.mark.parametrize("check", [None, True, Mock(return_value=1)])
def test_agent_read_requires_explicit_storage_approval(check):
    fs = Mock(dreaming_enabled=False, _can_read_visible_agent=check)
    ctx = RequestContext("T", "Lin", "", "session", "trace", visible_owner_spaces=VISIBLE)
    assert not ContextReader(fs, storage_backend="agfs").is_visible(TEAM, ctx)
    fs.exists.assert_not_called()
