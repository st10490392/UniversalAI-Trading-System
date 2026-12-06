import time
from types import SimpleNamespace as NS
from unittest.mock import Mock
import hashlib
import pytest
from fastapi.testclient import TestClient
import backend_licensing as licensing
import paper_control as core
from mt5_live_adapter import Adapter,resolve_symbol

INSTANCE = "0b5e1c2d-3e4f-4a5b-8c9d-0e1f2a3b4c5d"


@pytest.fixture
def api(tmp_path,monkeypatch):
    monkeypatch.setenv("PAPER_STATE_DB",str(tmp_path/"control.db"))
    monkeypatch.setenv("OWNER_MASTER_KEY","owner")
    monkeypatch.setenv("PAPER_ACCOUNTS_JSON",'{"desk":{"profile":"prop_firm_core","starting_balance":10000,"feed_token_env":"FEED","backend_instance_id":"'+INSTANCE+'"}}')
    monkeypatch.setenv("FEED","feed")
    return TestClient(core.app)


def headers(key,device="phone"):
    return {"Authorization":"Bearer "+key,"X-Device-ID":device}


def historic_license(api,scope,key,account="desk",login=None,server=None):
    """A row written before centralization: notification routing only, never trading."""
    digest=hashlib.sha256(key.encode()).hexdigest()
    with core.licenses.store() as db:
        db.execute("INSERT INTO mobile_license(id,digest,account,scope,expires,revoked,device,login,server,generation)"
                   " VALUES(?,?,?,?,?,0,NULL,?,?,0)",("lic-"+digest[:8],digest,account,scope,time.time()+3600,login,server))
    return key


def refuse(monkeypatch,reason="LICENCE_EXPIRED"):
    def post(url,hd,payload,timeout):
        return 403,{"data":{"schema_version":1,"checked_at":"2000-01-01T00:00:00+00:00",
                            "fresh_until":"2000-01-01T00:05:00+00:00","authorized":False,"reason":reason,
                            "instance_id":payload.get("instance_id") or INSTANCE,"account_type":"DEMO",
                            "mode":"PAPER","connectivity":"ONLINE","licence_status":reason,"expires_at":None,
                            "entitlements":[],"ea_entitled":False,"paper_trading_permitted":False,
                            "live_trading_permitted":False}}
    monkeypatch.setattr(licensing.client,"_post",post)
    licensing.client.invalidate()


def test_local_issuance_is_retired_and_notification_binding_survives(api):
    owner=headers("owner")
    assert api.post("/admin/licenses",headers=owner,json={"account":"desk","scope":"SIGNALS_ONLY"}).status_code==410
    key=historic_license(api,"SIGNALS_ONLY","uai_historic_signal_token")
    assert api.post("/admin/licenses/abc/revoke",headers=owner).status_code==410
    assert api.post("/admin/licenses/abc/reset",headers=owner).status_code==410
    h=headers(key)
    assert api.get("/market-bias?account=desk",headers=h).status_code==403
    assert api.post("/licenses/activate",headers=h,json={"device_id":"phone"}).is_success
    assert api.post("/licenses/activate",headers=h,json={"device_id":"other"}).status_code==403
    assert api.get("/market-bias?account=desk",headers=h).is_success
    assert api.get("/accounts/desk/alerts",headers=h).is_success
    assert api.get("/accounts/desk/status",headers=h).status_code==403
    assert api.post("/notifications/register-device",headers=h,json={"token":"mock-device"}).is_success
    with core.state("desk",{"profile":"prop_firm_core","starting_balance":10000}) as s:
        s.setdefault("alerts",[]).append({"id":"setup","symbol":"XAUUSD","side":"BUY"})
    assert api.get("/notifications/events",headers=h).json()[0]["alert"]["id"]=="setup"
    with core.licenses.store() as db:
        assert db.execute("SELECT count(*) FROM push_delivery").fetchone()[0]==1


def test_a_historic_license_never_authorizes_new_exposure(api,monkeypatch):
    """Notification scope still works; entries need the backend's answer."""
    key=historic_license(api,"EA_ONLY","uai_historic_ea_token","desk","123","Deriv-Demo")
    h=headers(key)
    assert api.post("/licenses/activate",headers=h,json={"device_id":"phone","mt5_account_id":"123","mt5_server":"Deriv-Demo"}).is_success
    assert api.get("/accounts/desk/alerts",headers=h).status_code==403
    assert api.get("/market-bias?account=desk",headers=h).status_code==403
    data=dict(mt5_account_id="123",mt5_server="Deriv-Demo",risk_mode="percent",risk_value=.25,
              daily_loss_cap=2,max_dd_cap=5,demo_live_execution=True)
    assert api.post("/ea/register-and-start",headers=h,json={**data,"mt5_account_id":"321"}).status_code==403
    assert api.post("/ea/register-and-start",headers=h,json=data).is_success
    url="/accounts/desk/execution-plan"
    assert api.get(url,headers=headers("feed")).json()["enabled"]  # backend says authorized
    refuse(monkeypatch)
    plan=api.get(url,headers=headers("feed")).json()
    assert plan["enabled"] is False and plan["positions"]==[]
    assert plan["authorization"].startswith("REFUSED:")
    assert api.get("/accounts/desk/status",headers=h).status_code==403


def test_paper_entries_require_backend_authorization(api,monkeypatch):
    """A refused authorization never means 'open a position'."""
    refuse(monkeypatch,reason="LICENCE_REVOKED")
    intent=dict(id="1",symbol="XAUUSD",strategy="Session ORB",side="BUY",stop=99.,target=103.)
    reply=api.post("/accounts/desk/paper-intents",headers=headers("feed"),json=intent)
    assert reply.json()["command"]=="WAIT" and "authorization refused" in reply.json()["reason"]


def test_local_broker_symbol_names_resolve():
    """Any broker's own symbol spelling resolves, and an explicit map wins."""
    m=Mock()
    m.symbol_info.side_effect=lambda name:None
    listed=lambda *names:[NS(name=n) for n in names]
    m.symbols_get.side_effect=lambda:listed("GER40","DE40m","USTEC","Gold.m")
    assert resolve_symbol(m,"Germany 40")=="GER40"
    assert resolve_symbol(m,"US Tech 100")=="USTEC"
    assert resolve_symbol(m,"XAUUSD")=="Gold.m"
    assert resolve_symbol(m,"US Tech 100",{"US Tech 100":["US100"]})=="US100"
    m.symbols_get.side_effect=lambda:listed("US100","NAS100","USTEC")
    with pytest.raises(ValueError): resolve_symbol(m,"US Tech 100")
    assert resolve_symbol(m,"US Tech 100",{"US Tech 100":["NAS100"]})=="NAS100"


def test_mt5_real_gate_symbol_mapping_and_idempotent_entry(tmp_path,monkeypatch):
    monkeypatch.delenv("ALLOW_REAL_ACCOUNTS",raising=False)
    m=Mock(ACCOUNT_TRADE_MODE_DEMO=0,ORDER_TYPE_BUY=0,ORDER_TYPE_SELL=1,
           TRADE_ACTION_DEAL=1,ORDER_FILLING_IOC=1,ORDER_FILLING_FOK=0,
           TRADE_RETCODE_DONE=10009,TRADE_RETCODE_DONE_PARTIAL=10010)
    info=NS(name="Gold.m",trade_tick_size=.01,volume_min=.01,volume_step=.01,volume_max=10.,filling_mode=2)
    m.symbol_info.side_effect=lambda name:info if name=="Gold.m" else None
    m.symbols_get.return_value=[info]
    assert resolve_symbol(m,"XAUUSD")=="Gold.m"
    a=NS(server="Deriv-Demo",login=123,trade_mode=2,equity=10000.,balance=10000.)
    m.account_info.return_value=a
    adapter=Adapter(m,"123","Deriv-Demo",tmp_path/"journal")
    with pytest.raises(ValueError): adapter.account()
    m.order_send.assert_not_called()
    a.trade_mode=0
    m.positions_get.return_value=[]
    m.symbol_info_tick.return_value=NS(time=int(time.time()),ask=100.,bid=99.99)
    m.order_calc_profit.return_value=-100.
    m.order_check.return_value=NS(retcode=0)
    m.order_send.return_value=NS(retcode=10009)
    plan=dict(enabled=True,risk=dict(max_dd_cap_pct=5,daily_loss_cap_pct=2,risk_pct=.5),
              positions=[dict(id="abc",opened_at=time.time(),symbol="XAUUSD",side="BUY",stop=99.,target=103.,volume=1.)])
    adapter.sync(plan);adapter.sync(plan)
    req=m.order_send.call_args.args[0]
    assert req["volume"]==.5 and req["sl"]==99 and req["tp"]==103
    assert m.order_send.call_count==1
