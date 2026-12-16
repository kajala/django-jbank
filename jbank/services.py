import logging
import os
from datetime import datetime, date, timedelta
from decimal import Decimal
from typing import Optional

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import QuerySet, Sum, Q, F
from django.utils.timezone import now
from django.utils.translation import gettext as _
from jacc.models import EntryType
from jutil.format import strip_media_root

from jbank.models import (
    AccountBalance,
    CurrencyExchange,
    ReferencePaymentBatch,
    ReferencePaymentBatchFile,
    ReferencePaymentRecord,
    Statement,
    StatementFile,
    PayoutStatus,
)
from jbank.svm import ASSIGNABLE_REFERENCE_PAYMENT_BATCH_HEADER_FIELDS, ASSIGNABLE_REFERENCE_PAYMENT_RECORD_FIELDS, get_account_by_account_number

logger = logging.getLogger(__name__)  # type: ignore


def create_account_balance(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    record_datetime: datetime,
    account_number: str,
    bic: str,
    balance: Decimal,
    available_balance: Decimal,
    credit_limit: Optional[Decimal] = None,
    currency: str = "EUR",
    **kwargs,  # noqa  # type: ignore
):
    return AccountBalance.objects.get_or_create(
        record_datetime=record_datetime,
        account_number=account_number,
        bic=bic,
        balance=balance,
        available_balance=available_balance,
        credit_limit=credit_limit,
        currency=currency,
    )[0]


def find_currency_exchange(target_currency: str, record_date: date, source_currency: str = "EUR", max_age_days: int = 7) -> Optional[CurrencyExchange]:
    qs = CurrencyExchange.objects.filter(
        target_currency=target_currency,
        source_currency=source_currency,
        unit_currency=source_currency,
        record_date__gte=record_date - timedelta(days=max_age_days),
        record_date__lte=record_date,
    ).exclude(exchange_rate=None)
    return qs.order_by("-record_date").first()


def get_currency_exchange_rate(target_currency: str, record_date: date, source_currency: str = "EUR", max_age_days: int = 7) -> Decimal:
    """
    Returns max week old currency exchange rate matching specified search criteria.
    Raises exception if suitable currency exchange rate not found.

    Args:
        target_currency: Target currency
        record_date: Preferred record date
        source_currency: Source currency. Default "EUR".
        max_age_days: Maximum age (days) from record_date for CurrencyExchange object to be considered valid.

    Returns:
        Decimal currency exchange rate from source currency to target currency.
    """
    xchg = find_currency_exchange(target_currency, record_date, source_currency, max_age_days)
    if xchg is None:
        raise ValidationError(_("No exchange rate for {} found for record date {}").format(target_currency, record_date))
    assert isinstance(xchg, CurrencyExchange)
    rate = xchg.exchange_rate
    assert isinstance(rate, Decimal)
    return rate


def convert_currency(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    source_amount: Decimal, source_currency: str, target_currency: str, record_date: Optional[date], unit_currency: str = "EUR", max_age_days: int = 7
) -> Decimal:
    """
    Converts currency from one to another.

    Args:
        source_amount: Amount in source currency
        source_currency: Source currency
        target_currency: Target currency
        record_date: Optional preferred record date. Default today.
        unit_currency: Unit currency which is used for fetching related rates. Default "EUR".
        max_age_days: Max age (days) for currency conversion data to be considered valid.

    Returns:
        Amount in target currency
    """
    assert unit_currency == "EUR"  # rates based on ECB
    source_currency = source_currency.upper()
    target_currency = target_currency.upper()
    unit_currency = unit_currency.upper()
    if record_date is None:
        record_date = now().date()
    amt = source_amount

    # calculate source amount in unit currency (default: EUR)
    if source_currency != unit_currency:
        amt /= get_currency_exchange_rate(source_currency, record_date, unit_currency)

    # calculate target amount in target currency
    if target_currency != unit_currency:
        amt *= get_currency_exchange_rate(target_currency, record_date, unit_currency, max_age_days)

    return amt.quantize(Decimal("1.000000"))


def filter_settlements_for_bank_reconciliation(queryset: QuerySet) -> QuerySet:
    """
    Returns settlements which potentially need bank reconciliation:
    1) is original (no parent) settlement type entry, and
    2) is not marked as reconciled, and
    3) sum amount of children is less than the amount

    Args:
        queryset: QuerySet

    Returns:
        QuerySet
    """
    queryset = queryset.filter(type__is_settlement=True, parent=None)  # original (non-derived) settlements only
    queryset = queryset.exclude(marked_reconciled=True)  # ignore entries marked as reconciled
    queryset = queryset.annotate(child_set_amount=Sum("child_set__amount"))  # sum amount of children
    return queryset.filter(Q(child_set=None) | Q(child_set_amount__lt=F("amount")))  # return those which don't have children or children amount not enough


def find_reference_payment_batch_by_svm_batch_data(file: ReferencePaymentBatchFile, batch_data: dict) -> Optional[ReferencePaymentBatch]:
    header = batch_data["header"]
    params = {}
    for k in ASSIGNABLE_REFERENCE_PAYMENT_BATCH_HEADER_FIELDS:
        params[k] = header[k]
    return ReferencePaymentBatch.objects.filter(file=file, **params).first()


def create_reference_payment_batch_by_svm_batch_data(file: ReferencePaymentBatchFile, batch_data: dict) -> ReferencePaymentBatch:
    header = batch_data["header"]
    params = {}
    for k in ASSIGNABLE_REFERENCE_PAYMENT_BATCH_HEADER_FIELDS:
        params[k] = header[k]
    batch = ReferencePaymentBatch(file=file, **params)
    batch.full_clean()
    batch.save()
    logger.info("ReferencePaymentBatch %s created to ReferencePaymentBatchFile %s", batch, file)
    return batch


def find_reference_payment_record_by_svm_record_data(file: ReferencePaymentBatchFile, rec_data: dict) -> Optional[ReferencePaymentRecord]:
    params = {}
    for k in ASSIGNABLE_REFERENCE_PAYMENT_RECORD_FIELDS:
        params[k] = rec_data[k]
    recs = list(ReferencePaymentRecord.objects.filter(batch__file=file, **params).order_by("id").distinct())
    if len(recs) == 0:
        return None
    if len(recs) > 1:
        logger.error("Multiple payment records match %s", rec_data)
        raise ValueError("Multiple payment records match")
    return recs[0]


def create_reference_payment_record_by_svm_record_data(batch: ReferencePaymentBatch, rec_data: dict) -> ReferencePaymentRecord:
    params = {}
    for k in ASSIGNABLE_REFERENCE_PAYMENT_RECORD_FIELDS:
        params[k] = rec_data[k]
    account = get_account_by_account_number(rec_data["account_number"])
    e_type = EntryType.objects.get(code=settings.E_BANK_REFERENCE_PAYMENT)
    line_number = rec_data["line_number"]
    rec = ReferencePaymentRecord(batch=batch, type=e_type, line_number=line_number, account=account, **params)
    rec.full_clean()
    rec.save()
    logger.info("ReferencePaymentRecord %s created to ReferencePaymentBatch %s", batch, batch)
    return rec


def is_statement_file_processed(full_path: str, verbose: bool = False) -> bool:
    """
    Checks if the statement file has been processed already.
    :param full_path: Full path to file name
    :param verbose: Extended debug output
    :return: True if file has been processed
    """
    if not full_path.startswith("/"):
        raise ValueError(_("This function only accepts absolute paths as input"))
    filename_base = os.path.basename(full_path)
    if Statement.objects.filter(name=filename_base).exists():
        if verbose:
            logger.info("Skipping existing bank statement file since name %s", filename_base)
        return True
    if StatementFile.objects.filter(original_filename=full_path).exists():
        if verbose:
            logger.info("Skipping existing bank statement file since original filename %s", full_path)
        return True
    file_rel = strip_media_root(full_path)
    if StatementFile.objects.filter(file=file_rel).exists():
        if verbose:
            logger.info("Skipping existing bank statement file since file %s", file_rel)
        return True
    return False


def is_reference_payment_file_processed(full_path: str, verbose: bool = False) -> bool:
    """
    Checks if the reference payment file has been processed already.
    :param full_path: Full path to file name
    :param verbose: Extended debug output
    :return: True if file has been processed
    """
    if not full_path.startswith("/"):
        raise ValueError(_("This function only accepts absolute paths as input"))
    filename_base = os.path.basename(full_path)
    if ReferencePaymentBatch.objects.filter(name=filename_base).exists():
        if verbose:
            logger.info("Skipping existing reference payment file since name %s", filename_base)
        return True
    if ReferencePaymentBatchFile.objects.filter(original_filename=full_path).exists():
        if verbose:
            logger.info("Skipping existing reference payment file since original filename %s", full_path)
        return True
    file_rel = strip_media_root(full_path)
    if ReferencePaymentBatchFile.objects.filter(file=file_rel).exists():
        if verbose:
            logger.info("Skipping existing reference payment file since file %s", file_rel)
        return True
    return False


def is_payout_status_file_processed(full_path: str, verbose: bool = False) -> bool:
    """
    Checks if payout status file has been processed already.
    :param full_path: Full path to file name
    :param verbose: Extended debug output
    :return: True if file has been processed
    """
    if not full_path.startswith("/"):
        raise ValueError(_("This function only accepts absolute paths as input"))
    filename_base = os.path.basename(full_path)
    if PayoutStatus.objects.filter(file_name=filename_base).exists():
        if verbose:
            logger.info("Skipping existing payout status file since file name %s", filename_base)
        return True
    file_rel = strip_media_root(full_path)
    if PayoutStatus.objects.filter(file_path=file_rel).exists():
        if verbose:
            logger.info("Skipping existing payout status file since file path %s", file_rel)
        return True
    return False
