"""Deployment availability remains distinguishable from dependency failures."""

import importlib

import pytest

from memorybot.config import BotConfig
from memorybot.models import BotError
from memorybot.worker import create_service


@pytest.mark.parametrize("path", ["/api/v1/bot/config", "/api/v1/bot/context"])
def test_disabled_deployment_reports_its_availability_reason(monkeypatch, path):
    application = importlib.import_module("server.app")
    monkeypatch.setattr(application, "_bot_service", None)
    monkeypatch.setattr(BotConfig, "load", lambda **kwargs: BotConfig(enabled=False))
    response = application.app.test_client().get(path, headers={"X-API-Key": "viewer-key"})
    print({"method": "GET", "path": path, "status": response.status_code, "body": response.json})
    assert response.status_code == 503
    assert response.json["error"]["code"] == "DEPENDENCY_UNAVAILABLE"
    assert response.json["error"]["message"] == "请配置机器人开启"
    assert response.json["error"]["details"]["reason"] == "BOT_DISABLED"


def test_disabled_worker_reports_the_same_availability_reason():
    with pytest.raises(BotError) as failure:
        create_service(object(), BotConfig(enabled=False))
    assert failure.value.status == 503
    assert failure.value.details == {"reason": "BOT_DISABLED"}
