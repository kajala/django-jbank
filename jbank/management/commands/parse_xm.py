import logging
import os
from pprint import pformat
from time import perf_counter
from django.utils.translation import gettext as _
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import CommandParser
from jutil.format import is_media_full_path, strip_media_root
from jbank.camt import CAMT054_FILE_SUFFIXES, camt054_parse_file, camt054_create_reference_payment_batch, camt054_parse_ntfctn_acct
from jbank.files import list_dir_files
from jbank.helpers import save_or_store_media, get_or_create_bank_account
from jbank.models import ReferencePaymentBatchFile
from jbank.parsers import parse_filename_suffix
from jutil.command import SafeCommand
from jbank.services import is_reference_payment_file_processed

logger = logging.getLogger(__name__)


class Command(SafeCommand):
    help = "Parses camt.054.001.02 files"

    def add_arguments(self, parser: CommandParser):
        parser.add_argument("path", type=str)
        parser.add_argument("--verbose", action="store_true")
        parser.add_argument("--test", action="store_true")
        parser.add_argument("--delete-old", action="store_true")
        parser.add_argument("--auto-create-accounts", action="store_true")
        parser.add_argument("--tag", type=str, default="")

    def do(self, *args, **options):  # pylint: disable=too-many-branches
        verbose = options["verbose"]
        files = list_dir_files(options["path"])
        for filename in files:
            filename_base = os.path.basename(filename)
            if parse_filename_suffix(filename_base).upper() not in CAMT054_FILE_SUFFIXES:
                if verbose:
                    logger.info("Ignoring non-camt.054 file %s", filename)
                continue

            if options["test"]:
                camt054_data = camt054_parse_file(filename)
                logger.debug("%s", pformat(camt054_data))
                continue

            if not is_media_full_path(filename):
                raise ImproperlyConfigured(_("Files must be under MEDIA_ROOT to detected correctly have they been processed or not"))

            if options["delete_old"]:
                obj = ReferencePaymentBatchFile.objects.get(file=strip_media_root(filename))
                logger.info("Deleting %s", obj)
                obj.delete()

            if is_reference_payment_file_processed(filename, verbose=verbose):
                continue

            logger.info("Importing camt.054 %s", filename)
            camt054_data = camt054_parse_file(filename)
            if options["verbose"]:
                logger.debug("%s", pformat(camt054_data))

            file = ReferencePaymentBatchFile(original_filename=filename, tag=options["tag"])
            file.save()
            save_or_store_media(file.file, filename)
            file.save(update_fields=["file"])

            for ntfctn in camt054_data["BkToCstmrDbtCdtNtfctn"]["Ntfctn"]:
                if options["auto_create_accounts"]:
                    account_number, currency = camt054_parse_ntfctn_acct(ntfctn)
                    if account_number:
                        get_or_create_bank_account(account_number, currency)

                timing_start = perf_counter()
                batch = camt054_create_reference_payment_batch(ntfctn, name=filename_base, file=file)
                logger.info("ReferencePaymentBatch %s created in %s", batch, perf_counter() - timing_start)

            logger.info("Marking camt.054 %s processed", file)
            file.mark_processed()
