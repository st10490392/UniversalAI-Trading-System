from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from phantom_fund import mcp_server
from phantom_fund.mcp_server import FundService
from phantom_fund.shield import AccountProfile, active_window
from phantom_fund.strategy.lsdf_engine import Setup

NOW = datetime(2026, 12, 8, 8, tzinfo=timezone.utc)


def live_service(tmp_path, monkeypatch):
    profile = AccountProfile.from_toml(Path(__file__).parents[1] / 'config/accounts.toml', 'headway_contest')
    setup = Setup('EURUSD', 'M5', 'long', 'PDL', 1, 3, 1.0995, 1.1005, 1.1, 1.099, 1.102, .001, 9)
    row = {'setup': setup, 'contract': {'tick_size': .00001, 'tick_value': 1.,
           'volume_min': .01, 'volume_step': .01, 'volume_max': .02, 'spread': .00001},
           'account_login': 201145482, 'equity': 60.31, 'peak_equity': 60.31,
           'daily_pnl': 0., 'daily_pnl_source': 'mt5_history_deals', 'risk_data_complete': True,
           'open_positions': 0, 'events': [], 'current_price': 1.1}
    monkeypatch.setattr(mcp_server, 'predict_setup_edge', lambda _: {'win_prob': .7, 'expected_r': .4})
    service = FundService(profile=profile, data_provider=lambda: [row], state_dir=tmp_path,
                          live_enabled=True, clock=lambda: NOW)
    return service, row


def test_live_scan_wires_spread_and_broker_volume_cap(tmp_path, monkeypatch):
    service, row = live_service(tmp_path, monkeypatch)
    approved = service.scan_active_windows()
    assert len(approved) == 1
    assert approved[0]['lot_size'] == .02
    row['contract']['spread'] = .0002
    assert service.scan_active_windows() == []
    del row['contract']['spread']
    assert service.scan_active_windows() == []


def test_live_scan_rejects_fallback_daily_pnl_source(tmp_path, monkeypatch):
    service, row = live_service(tmp_path, monkeypatch)
    row['daily_pnl_source'] = 'account_summary'
    row['risk_data_complete'] = True
    assert service.scan_active_windows() == []


@pytest.mark.parametrize('change,reason', [
    ('spread', 'spread_exceeds_risk_limit'),
    ('missing_spread', 'live_risk_data_unavailable'),
    ('equity', 'live_risk_data_unavailable'),
    ('daily_pnl', 'live_risk_data_unavailable'),
])
def test_live_execution_rechecks_fresh_risk_before_bridge(tmp_path, monkeypatch, change, reason):
    service, row = live_service(tmp_path, monkeypatch)
    signal = service.scan_active_windows()[0]
    if change == 'spread':
        row['contract']['spread'] = .0002
    elif change == 'missing_spread':
        del row['contract']['spread']
    else:
        row.pop(change)
    with pytest.raises(PermissionError, match=reason):
        service.execute_approved_signal(signal['signal_id'])
    assert not (tmp_path / 'trades.csv').exists()


@pytest.mark.parametrize('field', ['created_at', 'expires_at'])
def test_mcp_execution_rejects_noncanonical_aware_signal_timestamp(tmp_path, monkeypatch, field):
    service, _ = live_service(tmp_path, monkeypatch)
    signal = service.scan_active_windows()[0]
    service.signals[signal['signal_id']][field] = '20261208T081000+0000'

    with pytest.raises(PermissionError, match='signal_expired'):
        service.execute_approved_signal(signal['signal_id'])

    assert not (tmp_path / 'trades.csv').exists()


def test_gold_scan_without_correlated_group_does_not_abort_other_accounts(monkeypatch):
    from phantom_fund.bridge import scan_provider
    exporter = SimpleNamespace(_mt5=object(), bars=lambda *args: [
        {'time': int(NOW.timestamp()) - 300 * (40-i), 'open': 100, 'high': 101,
         'low': 99, 'close': 100} for i in range(40)])
    provider = scan_provider.MT5ScanProvider(exporter=exporter, allowed_symbols=('XAUUSD',))
    monkeypatch.setattr(provider, 'portfolio_status', lambda: {'risk_data_complete': True})
    monkeypatch.setattr(scan_provider, 'detect_setups', lambda *args, **kwargs: [])
    assert provider() == []


@pytest.mark.parametrize('bad_stamp', ['20261208', '2026-12-08T08:00:00', '1733644800'])
def test_bar_parser_rejects_digit_only_and_naive_timestamp_strings(bad_stamp):
    from phantom_fund.bridge.scan_provider import MT5ScanProvider

    row = {'time': bad_stamp, 'open': 1.0, 'high': 1.1, 'low': .9, 'close': 1.0}
    assert MT5ScanProvider._candles([row, row]) == []


def test_peak_equity_state_respects_isolated_state_directory(tmp_path, monkeypatch):
    from phantom_fund.bridge.scan_provider import MT5ScanProvider
    monkeypatch.chdir(tmp_path)
    isolated = tmp_path / 'isolated-state'
    monkeypatch.setenv('FUND_STATE_DIR', str(isolated))
    exporter = SimpleNamespace(_mt5=None, _mcp_connected=True, account_status=lambda: {
        'risk_data_complete': True, 'account_data_complete': True, 'positions_data_complete': True,
        'equity': 5000., 'balance': 5000., 'account_login': 123, 'open_positions': 0,
        'mt5_positions': [], 'daily_pnl': 0.}, history_deals=lambda start, end: [])
    assert MT5ScanProvider(exporter=exporter, broker_timezone='UTC').portfolio_status()['equity'] == 5000.
    assert (isolated / 'peak_equity_123.txt').exists()
    assert not (tmp_path / 'fund_state').exists()


def bracket_bridge():
    from phantom_fund.bridge.mt5_bridge import MT5Bridge
    sent, checked = [], []
    spec = SimpleNamespace(trade_tick_size=.00001, trade_tick_value=1.,
                           volume_min=.01, volume_step=.01, volume_max=100.)
    quote = SimpleNamespace(bid=1.1001, ask=1.10012, time_msc=int(NOW.timestamp()*1000))
    fake = SimpleNamespace(ACCOUNT_TRADE_MODE_CONTEST=1,
        account_info=lambda: SimpleNamespace(login=201145482, server='Headway-Real', trade_mode=1),
        positions_get=lambda: (), orders_get=lambda: (), symbol_info=lambda _: spec,
        symbol_info_tick=lambda _: quote, ORDER_TYPE_BUY_LIMIT=2, ORDER_TYPE_SELL_LIMIT=3,
        TRADE_ACTION_PENDING=5, ORDER_TIME_GTC=0, ORDER_TIME_SPECIFIED=2, ORDER_FILLING_RETURN=2,
        TRADE_RETCODE_DONE=10009, TRADE_RETCODE_PLACED=10008,
        order_check=lambda order: (checked.append(order) or SimpleNamespace(retcode=0)),
        order_send=lambda order: (sent.append(order) or SimpleNamespace(retcode=10009, order=77)))
    bridge = MT5Bridge(enabled=True, expected_login=201145482, expected_server='Headway-Real',
        expected_account_type='contest', allowed_symbols=('EURUSD', 'GBPUSD'), max_risk_per_trade=5.)
    bridge.mt5 = fake
    bridge.clock = lambda: NOW
    signal = {'symbol': 'EURUSD', 'broker_symbol': 'EURUSD', 'side': 'long', 'entry': 1.1,
              'stop_loss': 1.099, 'take_profit': 1.102, 'window': 'london',
              'created_at': NOW.isoformat(), 'expires_at': (NOW+timedelta(minutes=10)).isoformat()}
    return bridge, fake, quote, signal, sent, checked


def test_bridge_checks_fresh_quote_and_sends_expiring_pending_order():
    bridge, fake, quote, signal, sent, checked = bracket_bridge()
    assert bridge.place_bracket(signal, .02)['ticket'] == 77
    assert len(checked) == len(sent) == 1
    assert sent[0]['type_time'] == fake.ORDER_TIME_SPECIFIED
    assert sent[0]['expiration'] == int((NOW+timedelta(minutes=10)).timestamp())


@pytest.mark.parametrize('failure,reason', [
    ('spread', 'spread_exceeds_risk_limit'),
    ('stale', 'stale_or_invalid_quote'),
    ('expired', 'signal_expired'),
    ('check', 'order_check_failed'),
    ('positions_unknown', 'position_state_unavailable'),
    ('noncanonical_timestamp', 'signal_expired'),
    ('noncanonical_created_at', 'signal_expired'),
])
def test_bridge_rejects_unsafe_order_before_send(failure, reason):
    bridge, fake, quote, signal, sent, checked = bracket_bridge()
    if failure == 'spread':
        quote.ask = quote.bid+.0003
    elif failure == 'stale':
        quote.time_msc -= 60000
    elif failure == 'expired':
        signal['expires_at'] = (NOW-timedelta(seconds=1)).isoformat()
    elif failure == 'noncanonical_timestamp':
        signal['expires_at'] = '20261208T081000+0000'
    elif failure == 'noncanonical_created_at':
        signal['created_at'] = '20261208T080000+0000'
    elif failure == 'check':
        fake.order_check = lambda _: SimpleNamespace(retcode=10013)
    else:
        fake.positions_get = lambda: None
    with pytest.raises(PermissionError, match=reason):
        bridge.place_bracket(signal, .02)
    assert not sent


def test_demo_mt5_bridge_requires_exact_demo_mode_and_server():
    from phantom_fund.bridge.mt5_bridge import MT5Bridge
    from phantom_fund.shield import AccountProfile
    from pathlib import Path

    account = SimpleNamespace(login=77, server='Deriv-Demo', trade_mode=0)
    mt5 = SimpleNamespace(ACCOUNT_TRADE_MODE_DEMO=0, account_info=lambda: account)
    profile = AccountProfile.from_toml(Path(__file__).parents[1] / 'config/accounts.toml', 'deriv_synthetic_demo')
    bridge = MT5Bridge.for_profile(profile, enabled=True)

    assert bridge._account_matches(mt5)
    with pytest.raises(PermissionError, match='account_live_disabled'):
        bridge.place_bracket({}, .01)
    account.trade_mode = 1
    assert not bridge._account_matches(mt5)
    account.trade_mode = 0
    account.server = 'Deriv-Real'
    assert not bridge._account_matches(mt5)
    account.server = 'Deriv-Demo'
    unpinned = MT5Bridge(enabled=True, expected_account_type='demo')
    assert not unpinned._account_matches(mt5)


@pytest.mark.parametrize('score,edge', [
    (float('nan'), {'win_prob': .7, 'expected_r': .4}),
    (11., {'win_prob': .7, 'expected_r': .4}),
    (9., {'win_prob': .7, 'expected_r': float('nan')}),
    (9., {'win_prob': float('nan'), 'expected_r': .4}),
])
def test_live_scan_requires_finite_score_and_model_edge(tmp_path, monkeypatch, score, edge):
    from dataclasses import replace
    service, row = live_service(tmp_path, monkeypatch)
    row['setup'] = replace(row['setup'], score=score)
    monkeypatch.setattr(mcp_server, 'predict_setup_edge', lambda _: edge)
    assert service.scan_active_windows() == []


def test_live_closed_position_does_not_permanently_lock_later_windows(tmp_path, monkeypatch):
    service, row = live_service(tmp_path, monkeypatch)
    service.open_positions = 1  # prior live submission; actual terminal is now flat
    assert len(service.scan_active_windows()) == 1


@pytest.mark.parametrize('field,value', [('profile', False), ('profile', 'true'), ('signal', False), ('signal', 'true')])
def test_live_execution_requires_exact_account_and_signal_permission(tmp_path, monkeypatch, field, value):
    from dataclasses import replace
    service, _ = live_service(tmp_path, monkeypatch)
    signal = service.scan_active_windows()[0]
    if field == 'profile':
        service.profile = replace(service.profile, live_trading_enabled=value)
    else:
        service.signals[signal['signal_id']]['execution_enabled'] = value
    with pytest.raises(PermissionError, match='account_live_disabled|signal_execution_disabled'):
        service.execute_approved_signal(signal['signal_id'])


@pytest.mark.parametrize('status', ['filled', 'rejected'])
def test_receiver_consumption_survives_real_rescan_and_restart(tmp_path, monkeypatch, status):
    service, row = live_service(tmp_path, monkeypatch)
    signal = service.scan_active_windows()[0]
    account = service.profile.account_id
    assert service.claim_directive(account, signal['signal_id'], 'receiver')
    service.acknowledge_directive(account, signal['signal_id'], status, 'actual-receipt')
    service.scan_active_windows()  # executes cache.clear(), recreating this exact identity
    receipt = service.directive_receipt(account, signal['signal_id'])
    assert receipt is not None and receipt['status'] == status
    restarted = FundService(profile=service.profile, data_provider=lambda: [row], state_dir=tmp_path,
                            live_enabled=True, clock=lambda: NOW)
    restarted.scan_active_windows()
    assert not restarted.claim_directive(account, signal['signal_id'], 'receiver')
    receipt = restarted.directive_receipt(account, signal['signal_id'])
    assert receipt is not None and receipt['status'] == status


def test_weekend_session_is_not_executable():
    assert active_window(datetime(2026, 12, 12, 8, tzinfo=timezone.utc)) is None


def test_live_baseline_is_not_an_immutable_current_balance(tmp_path):
    import json
    root = Path(__file__).parents[1]
    instruments = json.loads((root / 'config/headway_contest_instruments.json').read_text())
    contracts = {item['symbol']: item for item in instruments['allowed_symbols']}
    account = SimpleNamespace(login=201145482, server='Headway-Real', trade_mode=1,
                              currency='USD', balance=61.12, equity=61.12, leverage=500,
                              trade_allowed=True, name='test')
    exporter = SimpleNamespace(connect=lambda: True, contract=lambda symbol: contracts[symbol],
        _mt5=SimpleNamespace(ACCOUNT_TRADE_MODE_CONTEST=1, account_info=lambda: account,
                             terminal_info=lambda: SimpleNamespace(trade_allowed=True)))
    profile = AccountProfile.from_toml(root / 'config/accounts.toml', 'headway_contest')
    service = FundService(profile=profile, data_provider=SimpleNamespace(exporter=exporter),
                          state_dir=tmp_path, live_enabled=True)
    assert service.verify_live_setup()['balance'] == 61.12


def test_timestamped_setup_identity_survives_rolling_index_reuse(tmp_path, monkeypatch):
    service, row = live_service(tmp_path, monkeypatch)
    row['setup_at'] = NOW.isoformat()
    first = service.scan_active_windows()[0]['signal_id']
    assert service.scan_active_windows()[0]['signal_id'] == first
    row['setup_at'] = (NOW-timedelta(days=1)).isoformat()
    assert service.scan_active_windows()[0]['signal_id'] != first


def test_same_physical_setup_cannot_reclaim_after_history_indices_shift(tmp_path, monkeypatch):
    from dataclasses import replace
    service, row = live_service(tmp_path, monkeypatch)
    row['setup_at'] = NOW.isoformat()
    first = service.scan_active_windows()[0]['signal_id']
    assert service.claim_directive(service.profile.account_id, first, 'mcp')
    row['setup'] = replace(row['setup'], sweep_index=100, fvg_index=103)
    shifted = service.scan_active_windows()[0]['signal_id']
    assert shifted == first
    assert not service.claim_directive(service.profile.account_id, shifted, 'mcp')
