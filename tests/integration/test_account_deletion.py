"""Suppression d'un compte et refus des écritures qui suivent, sur un vrai Postgres.

Les services ouvrent leurs propres transactions (nécessaire pour la concurrence) :
ces tests n'utilisent donc pas `prisma_tx` et nettoient derrière eux.
"""
import asyncio
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from chauff_cmn.models import User
from prisma import Prisma

from src.account_deletion import (
    AccountDeletedError,
    build_deletion_consumer,
    delete_account,
    lock_writable_accounts,
)
from src.settings import settings
from src.v1.services.claim import claim
from src.v1.services.transaction import burn, credit, transfer

CURRENCY = "DELETION_TEST"
DELETED, OTHER, ESCROW = 900, 901, -900
USERS = [DELETED, OTHER, ESCROW]


def _user(user_id: int) -> User:
    return User(user_id=str(user_id), pseudo="test")


@pytest_asyncio.fixture
async def currency(prisma_client: Prisma):
    currency = await prisma_client.currency.create(
        {"name": CURRENCY, "claimRate": 60, "claimLimit": 100}
    )
    yield currency
    for table in (prisma_client.wallet, prisma_client.claim, prisma_client.log):
        await table.delete_many(where={"currencyId": currency.id})
    await prisma_client.idempotencykey.delete_many(where={"userId": {"in": USERS}})
    await prisma_client.deletedaccount.delete_many(where={"userId": {"in": USERS}})
    await prisma_client.currency.delete(where={"id": currency.id})


async def _rows(db: Prisma, user_id: int) -> list[int]:
    where = {"userId": user_id}
    return [
        await db.wallet.count(where=where),
        await db.claim.count(where=where),
        await db.log.count(where=where),
        await db.idempotencykey.count(where=where),
    ]


async def _seed(db: Prisma, currency, user_id: int):
    await claim(db, _user(user_id), CURRENCY)
    await credit(db, _user(user_id), 50, CURRENCY, "test", "seed", f"seed:{user_id}", 200)


async def test_supprime_les_donnees_du_compte_seulement(prisma_client: Prisma, currency):
    await _seed(prisma_client, currency, DELETED)
    await _seed(prisma_client, currency, OTHER)

    await delete_account(prisma_client, DELETED)
    await delete_account(prisma_client, DELETED)  # idempotent

    assert await _rows(prisma_client, DELETED) == [0, 0, 0, 0]
    assert await _rows(prisma_client, OTHER) == [1, 1, 1, 1]
    assert await prisma_client.deletedaccount.count(where={"userId": DELETED}) == 1


async def test_compte_sans_donnees(prisma_client: Prisma, currency):
    await delete_account(prisma_client, DELETED)

    assert await prisma_client.deletedaccount.count(where={"userId": DELETED}) == 1


@pytest.mark.parametrize(
    "write",
    [
        lambda db: claim(db, _user(DELETED), CURRENCY),
        lambda db: credit(db, _user(DELETED), 5, CURRENCY, "s", "r", "late", 200),
        lambda db: burn(db, _user(DELETED), 5, CURRENCY, "d", "r", "late", 204),
        lambda db: transfer(db, ESCROW, DELETED, 5, CURRENCY, "payout", "late", 204),
        lambda db: transfer(db, DELETED, ESCROW, 5, CURRENCY, "bet", "late", 204),
    ],
    ids=["claim", "credit", "burn", "payout_entrant", "debit_sortant"],
)
async def test_toute_ecriture_est_refusee_apres_suppression(prisma_client: Prisma, currency, write):
    await prisma_client.wallet.create({"balance": 80, "currencyId": currency.id, "userId": ESCROW})
    await delete_account(prisma_client, DELETED)

    with pytest.raises(AccountDeletedError):
        await write(prisma_client)

    assert await _rows(prisma_client, DELETED) == [0, 0, 0, 0]
    assert await _rows(prisma_client, ESCROW) == [1, 0, 0, 0]
    escrow = await prisma_client.wallet.find_first(where={"userId": ESCROW})
    assert escrow.balance == 80


async def test_la_suppression_attend_l_ecriture_en_cours(prisma_client: Prisma, currency):
    async with prisma_client.tx() as tx:
        await lock_writable_accounts(tx, DELETED)
        deletion = asyncio.create_task(delete_account(prisma_client, DELETED))
        await asyncio.sleep(0.3)
        assert not deletion.done()
        await tx.wallet.create({"balance": 1, "currencyId": currency.id, "userId": DELETED})
    await deletion

    assert await _rows(prisma_client, DELETED) == [0, 0, 0, 0]


async def test_une_ecriture_attend_la_suppression_puis_est_refusee(prisma_client: Prisma, currency):
    await prisma_client.wallet.create({"balance": 80, "currencyId": currency.id, "userId": ESCROW})
    # Transaction tierce qui bloque la suppression après la prise de son verrou.
    async with prisma_client.tx() as blocker:
        await blocker.execute_raw('LOCK TABLE "wallet" IN SHARE MODE')
        deletion = asyncio.create_task(delete_account(prisma_client, DELETED))
        await asyncio.sleep(0.3)
        payout = asyncio.create_task(
            transfer(prisma_client, ESCROW, DELETED, 5, CURRENCY, "payout", "race", 204)
        )
        await asyncio.sleep(0.3)
        assert not deletion.done() and not payout.done()

    await deletion
    with pytest.raises(AccountDeletedError):
        await payout
    assert await _rows(prisma_client, DELETED) == [0, 0, 0, 0]


async def test_application_complete(prisma_client: Prisma, currency, monkeypatch):
    """Démarrage réel : la boucle consomme auth-service, puis l'API refuse le compte."""
    from init import app
    from src.v1.app import routes

    await _seed(prisma_client, currency, DELETED)
    acked = asyncio.Event()
    acks = []

    async def pending(_):
        now = datetime.now(timezone.utc).isoformat()
        return web.json_response({"deletions": [{"user_id": str(DELETED), "requested_at": now}]})

    async def ack(request):
        acks.append((request.match_info["user_id"], (await request.json())["status"]))
        acked.set()
        return web.json_response({})

    auth = web.Application()
    auth.router.add_get("/internal/deletions/pending", pending)
    auth.router.add_post("/internal/deletions/{user_id}/ack", ack)
    app.add_routes(routes)

    async with TestServer(auth) as auth_server:
        monkeypatch.setattr(settings, "auth_service_url", str(auth_server.make_url("/")))
        monkeypatch.setattr(settings, "deletion_token", "t" * 32)

        async with TestClient(TestServer(app)) as client:
            await asyncio.wait_for(acked.wait(), timeout=5)
            response = await client.post(
                "/transfer",
                headers={"X-Api-Key": settings.api_token},
                json={
                    "amount": 5,
                    "currency": CURRENCY,
                    "fromUserId": ESCROW,
                    "toUserId": DELETED,
                    "reason": "payout",
                    "idempotencyKey": "http",
                },
            )
            assert response.status == 400
            assert await response.json() == {"error": "account deleted"}

    assert acks == [(str(DELETED), "done")]
    assert await _rows(prisma_client, DELETED) == [0, 0, 0, 0]


@pytest.mark.parametrize("missing", ["auth_service_url", "deletion_token"])
def test_suivi_desactive_sans_configuration(monkeypatch, missing):
    monkeypatch.setattr(settings, "auth_service_url", "http://auth")
    monkeypatch.setattr(settings, "deletion_token", "t" * 32)
    monkeypatch.setattr(settings, missing, None)

    assert build_deletion_consumer(None) is None
