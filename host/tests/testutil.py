"""Shared test setup: put host/ on sys.path and provide a fake config object."""

import sys
from pathlib import Path
from types import SimpleNamespace

HOST = Path(__file__).resolve().parents[1]
if str(HOST) not in sys.path:
    sys.path.insert(0, str(HOST))


def fake_cfg(**kw):
    d = dict(username="user", password="s3cr3t pw!", agent_token="tok", rdp_port=33890,
             agent_port=47701, idle_minutes=30, _extra={})
    d.update(kw)
    return SimpleNamespace(**d)
