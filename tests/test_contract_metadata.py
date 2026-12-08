from types import SimpleNamespace

import pytest

from phantom_fund.quant.exporter import MT5Exporter
from phantom_fund.bridge.mt5_mcp_client import MT5MCPClient


@pytest.mark.parametrize('adapter', ['exporter', 'local_client', 'remote_client'])
def test_contract_retains_broker_maximum_volume(adapter):
    spec = SimpleNamespace(trade_tick_size=.00001, trade_tick_value=1., trade_contract_size=100000.,
                           volume_min=.01, volume_step=.01, volume_max=25.)
    local = SimpleNamespace(symbol_info=lambda _: spec,
                             symbol_info_tick=lambda _: SimpleNamespace(bid=1.1, ask=1.10002))
    if adapter == 'exporter':
        client = MT5Exporter()
        client._mt5 = local
    else:
        client = MT5MCPClient.__new__(MT5MCPClient)
        client.transport = 'local' if adapter == 'local_client' else 'http'
        client._mt5 = local
        client._find_tool = lambda _: 'contract'
        client.call_tool = lambda *args: {'tickSize': .00001, 'tickValue': 1., 'contractSize': 100000.,
                                         'volumeMin': .01, 'volumeStep': .01, 'volumeMax': 25., 'spread': .00002}
    assert client.contract('EURUSD')['volume_max'] == 25.
