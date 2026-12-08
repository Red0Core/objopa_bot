from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tg_bot.routers import currencies


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "amount", "rub", "eur"),
    [
        ("/rate 100/3 usd rub eur rub", "33.333", "3000", "30"),
        ("/rate (10 + 2,5) * 2 USD", "25", "2250", None),
        ("/rate 0,0125 USD RUB", "0.013", "1.125", None),
    ],
)
async def test_rate_calculates_amount_before_converting(monkeypatch, command, amount, rub, eur):
    response = MagicMock()
    response.json.return_value = {"rates": [{"char_code": "USD", "rate": 90.0}, {"char_code": "EUR", "rate": 100.0}]}
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.return_value = response
    monkeypatch.setattr(currencies.httpx, "AsyncClient", MagicMock(return_value=client))
    monkeypatch.setattr(currencies, "fetch_myfin_usd_rub", AsyncMock(return_value=None), raising=False)
    message = SimpleNamespace(text=command, reply=AsyncMock())

    await currencies.convert_currency_handler(message)

    client.get.assert_awaited_once()
    reply = message.reply.await_args.args[0]
    assert f"<code>{amount}</code> <b>USD</b>" in reply
    assert reply.count(f"<code>{rub}</code> <b>RUB</b>") == 1
    if eur is not None:
        assert f"<code>{eur}</code> <b>EUR</b>" in reply


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expression", "error"),
    [
        ("1/0", "На ноль делить нельзя"),
        ("0/0", "На ноль делить нельзя"),
        ("2**3", "Укажи число или выражение"),
        ("4//2", "Укажи число или выражение"),
        ("1/(", "Укажи число или выражение"),
    ],
)
async def test_rate_rejects_bad_amount_before_fetching_rates(monkeypatch, expression, error):
    client = MagicMock()
    monkeypatch.setattr(currencies.httpx, "AsyncClient", client)
    message = SimpleNamespace(text=f"/rate {expression} USD RUB", reply=AsyncMock())

    await currencies.convert_currency_handler(message)

    client.assert_not_called()
    assert error in message.reply.await_args.args[0]
