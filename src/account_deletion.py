"""Suppression des comptes publiée par auth-service, et refus des écritures qui suivent.

Ce module reste hors de `src.v1` : `init.py` l'importe, et `src.v1` importe `init`.
"""
from datetime import timedelta

from aiohttp import web
from chauff_cmn.deletion import DeletionConsumer
from prisma import Prisma

from .settings import settings

# Premier argument des verrous consultatifs Postgres « un compte » ; le second est le userId.
_LOCK_NAMESPACE = 0x636F696E  # "coin"


class AccountDeletedError(Exception):
    """Écriture visant un compte supprimé."""


async def lock_writable_accounts(tx: Prisma, *user_ids: int) -> None:
    """À appeler au début de toute transaction qui écrit pour ces comptes.

    Le verrou partagé, tenu jusqu'à la fin de la transaction, laisse les écritures
    se faire entre elles mais les exclut de `delete_account` : soit l'écriture se
    termine avant la suppression (qui efface alors ses lignes), soit elle attend
    la suppression puis voit l'id supprimé et est refusée.
    """
    for user_id in sorted(set(user_ids)):
        await tx.execute_raw(
            "SELECT pg_advisory_xact_lock_shared($1::int, $2::int)", _LOCK_NAMESPACE, user_id
        )
    if await tx.deletedaccount.count(where={"userId": {"in": list(user_ids)}}):
        raise AccountDeletedError()


async def delete_account(prisma: Prisma, user_id: int) -> None:
    """Retient l'id puis efface toutes les données du compte. Idempotent."""
    # Plus long que le délai par défaut (5 s) : il faut laisser finir les écritures en cours.
    async with prisma.tx(max_wait=timedelta(seconds=10), timeout=timedelta(seconds=30)) as tx:
        await tx.execute_raw(
            "SELECT pg_advisory_xact_lock($1::int, $2::int)", _LOCK_NAMESPACE, user_id
        )
        await tx.deletedaccount.create_many(data=[{"userId": user_id}], skip_duplicates=True)
        await tx.wallet.delete_many(where={"userId": user_id})
        await tx.claim.delete_many(where={"userId": user_id})
        await tx.log.delete_many(where={"userId": user_id})
        await tx.idempotencykey.delete_many(where={"userId": user_id})


def build_deletion_consumer(prisma: Prisma) -> DeletionConsumer | None:
    """None si le suivi n'est pas configuré (URL d'auth-service ou jeton absent)."""
    if not settings.auth_service_url or not settings.deletion_token:
        return None

    async def handle(user_id: str) -> None:
        await delete_account(prisma, int(user_id))

    return DeletionConsumer(settings.auth_service_url, settings.deletion_token, handle)


async def start_deletion_consumer(app: web.Application) -> None:
    consumer = build_deletion_consumer(app["prisma"])
    if consumer:
        consumer.start()
        app["deletion_consumer"] = consumer


async def stop_deletion_consumer(app: web.Application) -> None:
    consumer = app.get("deletion_consumer")
    if consumer:
        await consumer.stop()
