"""Use cases du module `wallet`.

**Instant de passage des écritures** — décision produit, les documents ne la tranchaient pas :

* **Dépôt** : aucune écriture à l'initiation. L'argent n'existe pas tant que l'opérateur n'a pas
  confirmé ; l'écrire plus tôt gonflerait un solde dépensable sur la foi d'une opération qui peut
  encore échouer. Échec → transaction `failed`, jamais aucune écriture.
* **Retrait** : écritures dès l'initiation (débit du client, crédit du compte suspense). Les fonds
  sont ainsi réservés — sans cela, dix retraits simultanés passeraient tous le contrôle de solde.
  Échec → contre-passation (§2 : « une correction se fait par une écriture inverse »), transaction
  d'origine marquée `reversed`.

Ce que cela donne des quatre statuts du §3.1 : `failed` = opération qui n'a jamais produit
d'écriture ; `reversed` = opération écrite puis annulée par contre-passation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from payfund_app.core.security import StepUpProof
from payfund_app.modules.wallet.application.ledger import LedgerService
from payfund_app.modules.wallet.domain.entities import (
    AccountType,
    Direction,
    PostingLine,
    TransactionStatus,
    TransactionType,
)
from payfund_app.modules.wallet.domain.errors import (
    AccountNotFound,
    CannotTransferToSelf,
    DepositMethodNotSupported,
    GatewayUnavailable,
    IdempotencyConflict,
    InvalidAmountError,
    InvalidPin,
    MerchantNotFound,
    PinLocked,
    PinAlreadySet,
    PinRequired,
    RecipientNotFound,
    RecoveryCodeInvalid,
    StepUpOtpRequired,
    StepUpProofAlreadyUsed,
    TransactionNotFound,
    WithdrawalNotSupported,
)
from payfund_app.modules.wallet.domain.money import Balance, InvalidAmount, Money
from payfund_app.modules.wallet.infra import gateways
from payfund_app.modules.wallet.infra.gateways import (
    GatewayStatus,
    PaymentGatewayPort,
    get_gateway,
)
from payfund_app.modules.wallet.infra.models import Account, LedgerEntry, Transaction
from payfund_app.modules.wallet.infra.repositories import (
    AccountRepository,
    GatewayAccountRepository,
    LedgerRepository,
    PinRecoveryAuditRepository,
    ConsumedStepUpProofRepository,
    OutboxRepository,
    TransactionPinRecoveryCodeRepository,
    TransactionPinRepository,
    TransactionRepository,
    UserPhoneRepository,
)
from payfund_app.shared_kernel.events.contracts import EventBusPort
from payfund_app.shared_kernel.events.types import PAYMENT_COMPLETED, Event


_PIN_HASHER = PasswordHasher()


def to_money(amount: int, currency: str = "XOF") -> Money:
    """Convertit une entrée utilisateur en `Money`, en traduisant l'erreur en 422."""
    try:
        return Money(amount, currency)
    except InvalidAmount as exc:
        raise InvalidAmountError(str(exc)) from exc


@dataclass
class TransferResult:
    transaction: Transaction
    money: Money
    replayed: bool


@dataclass
class DepositResult:
    transaction: Transaction
    authorization_url: str | None
    access_code: str | None


@dataclass
class ReconcileOutcome:
    transaction: Transaction | None
    # "not_found" | "missing_provider_reference" | "already_finalized"
    # | "amount_or_currency_mismatch" | "completed" | "failed" | "pending"
    status: str
    gateway_mode: str | None


class WalletUseCases:
    def __init__(
        self,
        session: Session,
        bus: EventBusPort | None = None,
        gateway: PaymentGatewayPort | None = None,
        step_up_threshold_xof: int | None = None,
    ) -> None:
        self.session = session
        self.accounts = AccountRepository(session)
        self.transactions = TransactionRepository(session)
        self.ledger_repo = LedgerRepository(session)
        self.phones = UserPhoneRepository(session)
        self.pins = TransactionPinRepository(session)
        self.pin_recovery_codes = TransactionPinRecoveryCodeRepository(session)
        self.consumed_step_up_proofs = ConsumedStepUpProofRepository(session)
        self.pin_recovery_audit = PinRecoveryAuditRepository(session)
        self.gateways = GatewayAccountRepository(session)
        self.outbox = OutboxRepository(session)
        self.ledger = LedgerService(session)
        self.bus = bus
        self._gateway = gateway
        self.step_up_threshold_xof = step_up_threshold_xof

    @property
    def gateway(self) -> PaymentGatewayPort:
        if self._gateway is None:
            self._gateway = get_gateway()
        return self._gateway

    # --- Provisionnement -----------------------------------------------------

    def provisionner_compte(self, user_id: uuid.UUID) -> Account:
        """Crée le compte wallet d'un utilisateur, à la réception de `user.registered`.

        DiddiFreeID §4 / Architecture §5 : « l'utilisateur n'a jamais besoin d'un appel explicite
        "créer mon wallet" ». Idempotent : un événement redélivré ne crée pas un second compte.
        """
        existing = self.accounts.get_by_user(user_id)
        if existing is not None:
            return existing
        return self.accounts.create(user_id=user_id, account_type=AccountType.USER)

    def provisionner_compte_marchand(self, user_id: uuid.UUID) -> Account:
        """Crée le compte marchand d'un utilisateur, de manière idempotente.

        Utile pour les modules qui veulent encaisser via QR sans que l'opérateur support doive
        bricoler une ligne SQL. Le compte marchand reste distinct du wallet personnel.
        """
        existing = self.accounts.get_by_user(user_id, account_type=AccountType.MERCHANT)
        if existing is not None:
            return existing
        return self.accounts.create(user_id=user_id, account_type=AccountType.MERCHANT)

    def compte_de(self, user_id: uuid.UUID) -> Account:
        account = self.accounts.get_by_user(user_id)
        if account is None:
            # Self-heal: if the `user.registered` event was missed or replay hasn't happened yet,
            # create the personal wallet lazily the first time the user actually touches Payfund.
            account = self.provisionner_compte(user_id)
        return account

    def has_pin(self, user_id: uuid.UUID) -> bool:
        return self.pins.get(self.compte_de(user_id).id) is not None

    def pin_status(self, user_id: uuid.UUID) -> tuple[Account, object | None]:
        account = self.compte_de(user_id)
        return account, self.pins.get(account.id)

    def verifier_pin_utilisateur(self, user_id: uuid.UUID, pin: str) -> None:
        self._verify_pin(self.compte_de(user_id).id, pin)

    def _hash_pin(self, pin: str) -> str:
        return _PIN_HASHER.hash(pin)

    def _legacy_pin_hash(self, pin: str, salt: str) -> str:
        return hashlib.sha256(f"{salt}:{pin}".encode()).hexdigest()

    def _hash_recovery_code(self, code: str) -> str:
        return hashlib.sha256(code.encode()).hexdigest()

    def _verify_pin(self, account_id: uuid.UUID, pin: str) -> None:
        row = self.pins.get(account_id)
        if row is None:
            raise PinRequired()
        now = datetime.now(timezone.utc)
        if row.locked_until is not None and row.locked_until > now:
            raise PinLocked(details={"locked_until": row.locked_until})
        valid = False
        if row.pin_hash.startswith("$argon2id$"):
            try:
                valid = _PIN_HASHER.verify(row.pin_hash, pin)
            except (InvalidHashError, VerificationError):
                valid = False
        else:
            expected = self._legacy_pin_hash(pin, row.pin_salt)
            valid = hmac.compare_digest(expected, row.pin_hash)

        if not valid:
            attempts = self.pins.register_failure(row)
            raise InvalidPin(details={"attempts": attempts, "remaining": max(0, 5 - attempts)})

        if not row.pin_hash.startswith("$argon2id$") or _PIN_HASHER.check_needs_rehash(
            row.pin_hash
        ):
            row.pin_hash = self._hash_pin(pin)
            row.pin_salt = "argon2id"
        self.pins.clear_lock(row)

    def _ensure_password_policy(self, pin: str, confirm_pin: str) -> None:
        if pin != confirm_pin:
            raise InvalidPin("Les deux PIN ne correspondent pas.")

    def define_pin(
        self,
        *,
        user_id: uuid.UUID,
        pin: str,
        confirm_pin: str,
        proof: StepUpProof,
    ) -> dict:
        account = self.compte_de(user_id)
        if self.pins.get(account.id) is not None:
            raise PinAlreadySet()
        self._ensure_password_policy(pin, confirm_pin)
        self._consume_step_up_proof(
            proof=proof,
            user_id=user_id,
            purpose="wallet.pin.set",
        )
        row = self.pins.set_pin(
            account_id=account.id,
            pin_hash=self._hash_pin(pin),
            pin_salt="argon2id",
        )
        recovery_codes = []
        for _ in range(6):
            code = secrets.token_urlsafe(8)
            self.pin_recovery_codes.add(
                account_id=account.id, code_hash=self._hash_recovery_code(code)
            )
            recovery_codes.append(code)
        return {"account": account, "pin": row, "recovery_codes": recovery_codes}

    def change_pin(
        self, *, user_id: uuid.UUID, current_pin: str, new_pin: str, confirm_new_pin: str
    ) -> dict:
        account = self.compte_de(user_id)
        self._ensure_password_policy(new_pin, confirm_new_pin)
        self._verify_pin(account.id, current_pin)
        row = self.pins.set_pin(
            account_id=account.id,
            pin_hash=self._hash_pin(new_pin),
            pin_salt="argon2id",
        )
        return {"account": account, "pin": row}

    def lookup_recipient_display_name(self, phone: str) -> str | None:
        user_id = self.phones.user_id_for(phone)
        if user_id is None:
            return None
        visible = phone[-4:] if len(phone) >= 4 else phone
        return f"Compte se terminant par {visible}"

    def reset_pin_with_recovery(
        self, *, user_id: uuid.UUID, recovery_code: str, new_pin: str, confirm_new_pin: str
    ) -> dict:
        account = self.compte_de(user_id)
        self._ensure_password_policy(new_pin, confirm_new_pin)
        code_hash = self._hash_recovery_code(recovery_code)
        rows = self.pin_recovery_codes.list_for_account(account.id)
        match = None
        for row in rows:
            if row.consumed_at is None and hmac.compare_digest(row.code_hash, code_hash):
                match = row
                break
        if match is None:
            raise RecoveryCodeInvalid()
        match.consumed_at = datetime.now(timezone.utc)
        self.pins.set_pin(
            account_id=account.id,
            pin_hash=self._hash_pin(new_pin),
            pin_salt="argon2id",
        )
        return {"account": account}

    def admin_reset_pin(
        self,
        *,
        admin_user_id: uuid.UUID | None,
        user_id: uuid.UUID,
        new_pin: str,
        confirm_new_pin: str,
        reason: str,
    ) -> dict:
        account = self.compte_de(user_id)
        self._ensure_password_policy(new_pin, confirm_new_pin)
        row = self.pins.set_pin(
            account_id=account.id,
            pin_hash=self._hash_pin(new_pin),
            pin_salt="argon2id",
        )
        recovery_codes = []
        for _ in range(6):
            code = secrets.token_urlsafe(8)
            self.pin_recovery_codes.add(
                account_id=account.id, code_hash=self._hash_recovery_code(code)
            )
            recovery_codes.append(code)
        self.pin_recovery_audit.add(
            account_id=account.id,
            actor_user_id=admin_user_id,
            action="admin_reset_pin",
            reason=reason,
            metadata={"recovery_codes_issued": len(recovery_codes)},
        )
        return {"account": account, "pin": row, "recovery_codes": recovery_codes}

    def _consume_step_up_proof(
        self, *, proof: StepUpProof, user_id: uuid.UUID, purpose: str
    ) -> None:
        if proof.user_id != user_id or proof.purpose != purpose:
            from payfund_app.core.errors import StepUpProofInvalid

            raise StepUpProofInvalid()
        if self.consumed_step_up_proofs.get(proof.jti) is not None:
            raise StepUpProofAlreadyUsed()
        try:
            with self.session.begin_nested():
                self.consumed_step_up_proofs.add(
                    jti=proof.jti,
                    user_id=user_id,
                    purpose=purpose,
                    expires_at=proof.expires_at,
                )
        except IntegrityError as exc:
            raise StepUpProofAlreadyUsed() from exc

    def _require_transfer_step_up(
        self, *, user_id: uuid.UUID, amount: int, proof: StepUpProof | None
    ) -> None:
        if self.step_up_threshold_xof is None:
            raise RuntimeError("La politique step-up n'a pas ete injectee.")
        if amount < self.step_up_threshold_xof:
            return
        if proof is None:
            raise StepUpOtpRequired()
        self._consume_step_up_proof(
            proof=proof,
            user_id=user_id,
            purpose="wallet.transfer.high_value",
        )

    # --- Lecture -------------------------------------------------------------

    def consulter_solde(self, user_id: uuid.UUID) -> tuple[Account, Balance]:
        account = self.compte_de(user_id)
        return account, self.accounts.balance(account.id)

    def consulter_historique(
        self,
        user_id: uuid.UUID,
        *,
        origin_module: str | None = None,
        type_: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[tuple[Transaction, LedgerEntry]], int]:
        account = self.compte_de(user_id)
        return self.transactions.history(
            account.id,
            origin_module=origin_module,
            type_=type_,
            from_date=from_date,
            to_date=to_date,
            page=page,
            page_size=page_size,
        )

    def consulter_transaction(
        self, user_id: uuid.UUID, transaction_id: uuid.UUID
    ) -> tuple[Transaction, LedgerEntry | None]:
        account = self.compte_de(user_id)
        transaction = self.transactions.get(transaction_id)
        if transaction is None:
            raise TransactionNotFound()
        entry = self.ledger_repo.entry_for_account(transaction_id, account.id)
        if entry is None and transaction.account_id != account.id:
            # Ni écriture sur le compte de l'appelant, ni opération initiée par lui : on ne
            # révèle pas l'existence de la transaction d'un tiers.
            raise TransactionNotFound()
        return transaction, entry

    # --- Écriture ------------------------------------------------------------

    def transferer_p2p(
        self,
        *,
        user_id: uuid.UUID,
        recipient_phone: str,
        amount: int,
        pin: str,
        proof: StepUpProof | None = None,
        idempotency_key: str,
    ) -> TransferResult:
        """Transfert P2P interne — synchrone, les deux écritures dans la même transaction DB
        (Contrat API §1)."""
        source = self.compte_de(user_id)
        self._verify_pin(source.id, pin)
        montant = to_money(amount, source.currency)
        if not montant.is_positive():
            raise InvalidAmountError("Le montant doit être strictement positif.")

        recipient_user_id = self.phones.user_id_for(recipient_phone)
        if recipient_user_id is None:
            raise RecipientNotFound()
        if recipient_user_id == user_id:
            raise CannotTransferToSelf()

        destination = self.accounts.get_by_user(recipient_user_id)
        if destination is None:
            raise RecipientNotFound()

        existing = self.transactions.get_by_idempotency_key(idempotency_key)
        if existing is not None:
            source_entry = self.ledger_repo.entry_for_account(existing.id, source.id)
            destination_entry = self.ledger_repo.entry_for_account(
                existing.id, destination.id
            )
            if (
                existing.type != str(TransactionType.P2P_TRANSFER)
                or source_entry is None
                or source_entry.direction != str(Direction.DEBIT)
                or destination_entry is None
                or destination_entry.direction != str(Direction.CREDIT)
                or Money.from_db(source_entry.amount, source_entry.currency) != montant
            ):
                raise IdempotencyConflict()
            return TransferResult(existing, montant, True)

        self._require_transfer_step_up(user_id=user_id, amount=amount, proof=proof)

        transaction, replayed = self.ledger.transfer(
            source_account_id=source.id,
            destination_account_id=destination.id,
            montant=montant,
            type_=str(TransactionType.P2P_TRANSFER),
            reference=f"wallet:p2p:{user_id}",
            idempotency_key=idempotency_key,
            origin_module="wallet",
        )
        if not replayed:
            self._publish_completed(transaction, montant)
        return TransferResult(transaction, montant, replayed)

    def payer_marchand(
        self,
        *,
        user_id: uuid.UUID,
        merchant_account_id: uuid.UUID,
        amount: int,
        pin: str,
        origin_module: str | None,
        business_reference: str | None,
        idempotency_key: str,
    ) -> TransferResult:
        """Paiement marchand. Le `merchant_account_id` est fourni par le QR scanné (§1)."""
        source = self.compte_de(user_id)
        self._verify_pin(source.id, pin)
        montant = to_money(amount, source.currency)
        if not montant.is_positive():
            raise InvalidAmountError("Le montant doit être strictement positif.")

        merchant = self.accounts.get(merchant_account_id)
        if merchant is None or merchant.account_type != str(AccountType.MERCHANT):
            raise MerchantNotFound()
        if merchant.id == source.id:
            raise CannotTransferToSelf()

        transaction, replayed = self.ledger.transfer(
            source_account_id=source.id,
            destination_account_id=merchant.id,
            montant=montant,
            type_=str(TransactionType.MERCHANT_PAYMENT),
            reference=f"wallet:merchant:{merchant.id}",
            idempotency_key=idempotency_key,
            origin_module=origin_module,
        )
        if business_reference is not None:
            transaction.business_reference = business_reference
            self.session.flush()
        if not replayed:
            self._publish_completed(transaction, montant)
        return TransferResult(transaction, montant, replayed)

    # --- Interne -------------------------------------------------------------

    def _publish_completed(self, transaction: Transaction, montant: Money) -> None:
        if transaction.status != str(TransactionStatus.COMPLETED):
            return
        if self.bus is None:
            self.outbox.enqueue(
                event_name=PAYMENT_COMPLETED,
                payload={
                    "transaction_id": str(transaction.id),
                    "type": transaction.type,
                    "amount": montant.amount,
                    "currency": montant.currency,
                    "origin_module": transaction.origin_module,
                },
            )
            return
        event = Event(
            PAYMENT_COMPLETED,
            {
                "transaction_id": str(transaction.id),
                "type": transaction.type,
                "amount": montant.amount,
                "currency": montant.currency,
                "origin_module": transaction.origin_module,
            },
        )
        self.outbox.enqueue(event_name=event.event, payload=event.payload)
        self.bus.publish(event)

    def montant_vu_par(self, entry: LedgerEntry) -> tuple[Money, str]:
        """Montant et sens d'une transaction du point de vue du compte de l'appelant."""
        return Money.from_db(entry.amount, entry.currency), entry.direction

    # --- Dépôt et retrait ----------------------------------------------------

    def _compte_suspense(self, gateway_mode: str, currency: str = "XOF") -> uuid.UUID:
        """Compte technique du *processeur*, créé à la première utilisation.

        C'est le « compte technique "Mobile Money suspense" représentant les fonds encaissés côté
        opérateur mais pas encore réconciliés » du §2. Bucketé par processeur (`gateway_mode`,
        ex. "paystack", "pawapay") et non par opérateur télécom sous-jacent (mtn_momo, orange_money,
        ...) : un processeur comme PawaPay règle en une seule relation de règlement quel que soit le
        télécom emprunté, donc c'est cette granularité qui correspond à la réalité comptable.
        """
        existing = self.gateways.account_id_for(gateway_mode)
        if existing is not None:
            return existing
        account = self.accounts.create(
            user_id=None,
            account_type=AccountType.TECHNICAL,
            currency=currency,
            reference=f"gateway:{gateway_mode}",
            allows_negative_balance=True,
        )
        self.gateways.register(gateway_mode, account.id)
        return account.id

    def deposer(
        self,
        *,
        user_id: uuid.UUID,
        provider: str,
        amount: int,
        phone: str,
        email: str | None,
        idempotency_key: str,
    ) -> DepositResult:
        """Initie un dépôt. **Aucune écriture** tant que l'opérateur n'a pas confirmé."""
        rejeu = self.transactions.get_by_idempotency_key(idempotency_key)
        if rejeu is not None:
            return DepositResult(rejeu, rejeu.authorization_url, rejeu.access_code)

        compte = self.compte_de(user_id)
        # Le montant reçu est exprimé dans l'unité mineure de la devise du compte.
        montant = to_money(amount, compte.currency)
        if not montant.is_positive():
            raise InvalidAmountError("Le montant doit être strictement positif.")
        gateway = gateways.gateway_for_provider(provider, fallback=self.gateway)
        gateway_mode = gateway.mode
        self._compte_suspense(gateway_mode, compte.currency)
        if provider == "paystack" and not email:
            raise InvalidAmountError("L'adresse e-mail est requise pour Paystack.")

        transaction = self.transactions.create(
            type_=str(TransactionType.DEPOSIT),
            status=str(TransactionStatus.PENDING),
            origin_module="wallet",
            idempotency_key=idempotency_key,
            account_id=compte.id,
            money=montant,
        )
        transaction.gateway_mode = gateway_mode

        try:
            operation = gateway.initier_depot(
                provider=provider,
                phone=phone,
                email=email,
                montant=montant.amount,
                reference=str(transaction.id),
            )
        except NotImplementedError as exc:
            raise DepositMethodNotSupported(str(exc) or None) from exc
        except Exception as exc:
            raise GatewayUnavailable() from exc

        transaction.provider_reference = operation.provider_reference
        transaction.authorization_url = operation.authorization_url
        transaction.access_code = operation.access_code
        self.session.flush()

        if operation.status is GatewayStatus.COMPLETED:
            self.confirmer_operation(transaction.id, gateway_mode=gateway_mode)
        elif operation.status is GatewayStatus.FAILED:
            self.echouer_operation(transaction.id, gateway_mode=gateway_mode)

        return DepositResult(transaction, operation.authorization_url, operation.access_code)

    def retirer(
        self,
        *,
        user_id: uuid.UUID,
        provider: str,
        amount: int,
        phone: str,
        pin: str,
        idempotency_key: str,
    ) -> Transaction:
        """Initie un retrait. Les écritures sont passées **tout de suite** : les fonds quittent
        le compte du client vers le compte suspense, donc ils sont réservés."""
        compte = self.compte_de(user_id)
        self._verify_pin(compte.id, pin)
        rejeu = self.transactions.get_by_idempotency_key(idempotency_key)
        if rejeu is not None:
            return rejeu
        montant = to_money(amount, compte.currency)
        if not montant.is_positive():
            raise InvalidAmountError("Le montant doit être strictement positif.")
        gateway = gateways.gateway_for_provider(provider, fallback=self.gateway)
        if not gateway.supports_withdrawal(provider):
            raise WithdrawalNotSupported()
        gateway_mode = gateway.mode
        suspense_id = self._compte_suspense(gateway_mode, compte.currency)

        transaction, _ = self.ledger.transfer(
            source_account_id=compte.id,
            destination_account_id=suspense_id,
            montant=montant,
            type_=str(TransactionType.WITHDRAWAL),
            reference=f"wallet:withdrawal:{provider}",
            idempotency_key=idempotency_key,
            origin_module="wallet",
            status=TransactionStatus.PENDING,
        )
        transaction.account_id = compte.id
        transaction.amount = montant.to_db()
        transaction.currency = montant.currency
        transaction.gateway_mode = gateway_mode
        self.session.flush()

        try:
            operation = gateway.initier_retrait(
                provider=provider,
                phone=phone,
                montant=montant.amount,
                reference=str(transaction.id),
            )
        except NotImplementedError as exc:
            raise WithdrawalNotSupported(str(exc) or None) from exc
        except Exception as exc:
            raise GatewayUnavailable() from exc

        transaction.provider_reference = operation.provider_reference
        self.session.flush()

        if operation.status is GatewayStatus.COMPLETED:
            self.confirmer_operation(transaction.id, gateway_mode=gateway_mode)
        elif operation.status is GatewayStatus.FAILED:
            self.echouer_operation(transaction.id, gateway_mode=gateway_mode)

        return transaction

    def confirmer_operation(self, transaction_id: uuid.UUID, *, gateway_mode: str) -> Transaction:
        """L'opérateur a confirmé l'opération.

        Dépôt : c'est ici que les deux écritures sont passées. Retrait : elles existent déjà, on
        se contente de clore la transaction.
        """
        transaction = self.transactions.get(transaction_id)
        if transaction is None:
            raise TransactionNotFound()
        if transaction.status != str(TransactionStatus.PENDING):
            return transaction

        if transaction.type == str(TransactionType.DEPOSIT):
            montant = Money.from_db(transaction.amount, transaction.currency or "XOF")
            suspense_id = self._compte_suspense(gateway_mode)
            self.ledger.post_sur_transaction(
                transaction,
                lines=[
                    PostingLine(
                        suspense_id,
                        Direction.DEBIT,
                        montant,
                        f"wallet:deposit:{gateway_mode}",
                    ),
                    PostingLine(
                        transaction.account_id,
                        Direction.CREDIT,
                        montant,
                        f"wallet:deposit:{gateway_mode}",
                    ),
                ],
            )

        self.transactions.marquer(transaction, TransactionStatus.COMPLETED)
        if transaction.amount is not None:
            self._publish_completed(
                transaction, Money.from_db(transaction.amount, transaction.currency or "XOF")
            )
        return transaction

    def echouer_operation(self, transaction_id: uuid.UUID, *, gateway_mode: str) -> Transaction:
        """L'opérateur a rejeté l'opération.

        Dépôt : aucune écriture n'avait été passée, la transaction devient simplement `failed`.
        Retrait : les fonds avaient quitté le compte, il faut les y ramener par contre-passation
        — jamais par un `UPDATE`/`DELETE` sur les écritures d'origine (§2).
        """
        transaction = self.transactions.get(transaction_id)
        if transaction is None:
            raise TransactionNotFound()
        if transaction.status != str(TransactionStatus.PENDING):
            return transaction

        if transaction.type == str(TransactionType.WITHDRAWAL):
            self.ledger.contre_passer(transaction, reference=f"wallet:reversal:{gateway_mode}")
            self.transactions.marquer(transaction, TransactionStatus.REVERSED)
        else:
            self.transactions.marquer(transaction, TransactionStatus.FAILED)
        return transaction

    # --- Réconciliation -------------------------------------------------------

    def reconcile_transaction(self, transaction_id: uuid.UUID) -> ReconcileOutcome:
        """Cœur partagé de la réconciliation, indépendant du processeur et de l'appelant.

        Utilisé à la fois par la route HTTP `/ops/wallet/reconcile/{id}` et par le sweep
        `ops.maintenance.reconcile_pending_paystack_deposits` : un seul endroit sait comment
        interroger un adaptateur, comparer montant/devise, et confirmer/échouer une transaction.
        Choisit `verifier_depot` ou `verifier_retrait` selon `transaction.type`, et résout
        l'adaptateur via `Transaction.gateway_mode` — jamais via le mode global courant, pour
        rester correct même après un changement de PAYMENT_GATEWAY_MODE.
        """
        transaction = self.transactions.get(transaction_id)
        if transaction is None:
            return ReconcileOutcome(transaction=None, status="not_found", gateway_mode=None)
        if transaction.provider_reference is None:
            return ReconcileOutcome(
                transaction=transaction, status="missing_provider_reference", gateway_mode=None
            )
        if transaction.status in {
            str(TransactionStatus.COMPLETED),
            str(TransactionStatus.FAILED),
            str(TransactionStatus.REVERSED),
        }:
            return ReconcileOutcome(
                transaction=transaction,
                status="already_finalized",
                gateway_mode=transaction.gateway_mode,
            )

        # Lignes historiques (avant l'ajout de gateway_mode) : seul "paystack" a jamais tourné
        # en production, donc c'est le seul choix de repli correct.
        gateway_mode = transaction.gateway_mode or "paystack"
        gateway = gateways.gateway_for_mode(gateway_mode)
        verifier = (
            gateway.verifier_retrait
            if transaction.type == str(TransactionType.WITHDRAWAL)
            else gateway.verifier_depot
        )
        result = verifier(transaction.provider_reference)

        if result.status is GatewayStatus.COMPLETED:
            if result.amount is not None and (
                result.amount != transaction.amount or result.currency != transaction.currency
            ):
                return ReconcileOutcome(
                    transaction=transaction,
                    status="amount_or_currency_mismatch",
                    gateway_mode=gateway_mode,
                )
            self.confirmer_operation(transaction.id, gateway_mode=gateway_mode)
            return ReconcileOutcome(
                transaction=transaction, status="completed", gateway_mode=gateway_mode
            )
        if result.status is GatewayStatus.FAILED:
            self.echouer_operation(transaction.id, gateway_mode=gateway_mode)
            return ReconcileOutcome(
                transaction=transaction, status="failed", gateway_mode=gateway_mode
            )
        return ReconcileOutcome(
            transaction=transaction, status="pending", gateway_mode=gateway_mode
        )
