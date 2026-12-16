import logging
import os
from pprint import pformat
from time import perf_counter
from django.core.exceptions import ImproperlyConfigured
from django.utils.translation import gettext as _
from django.core.management.base import CommandParser
from django.utils.timezone import now
from jutil.format import is_media_full_path, strip_media_root
from jbank.helpers import get_or_create_bank_account, save_or_store_media
from jbank.files import list_dir_files
from jbank.models import ReferencePaymentBatchFile
from jbank.parsers import parse_filename_suffix
from jbank.services import is_reference_payment_file_processed
from jbank.svm import parse_svm_batches_from_file, SVM_STATEMENT_SUFFIXES, create_reference_payment_batch
from jutil.command import SafeCommand

logger = logging.getLogger(__name__)


class Command(SafeCommand):
    help = "Parses bank settlement .SVM (saapuvat viitemaksut) files"

    def add_arguments(self, parser: CommandParser):
        parser.add_argument("path", type=str)
        parser.add_argument("--verbose", action="store_true")
        parser.add_argument("--test", action="store_true")
        parser.add_argument("--delete-old", action="store_true")
        parser.add_argument("--auto-create-accounts", action="store_true")
        parser.add_argument("--resolve-original-filenames", action="store_true")
        parser.add_argument("--tag", type=str, default="")

    def do(self, *args, **options):  # pylint: disable=too-many-branches,too-many-locals
        files = list_dir_files(options["path"])
        verbose = options["verbose"]
        for filename in files:
            file_basename = os.path.basename(filename)
            if parse_filename_suffix(file_basename).upper() not in SVM_STATEMENT_SUFFIXES:
                if verbose:
                    logger.info("Ignoring non-SVM file %s", filename)
                continue

            if options["test"]:
                batches = parse_svm_batches_from_file(filename)
                logger.info("%s", pformat(batches))
                continue

            if not is_media_full_path(filename):
                raise ImproperlyConfigured(_("Files must be under MEDIA_ROOT to detected correctly have they been processed or not"))

            if options["resolve_original_filenames"]:
                found = ReferencePaymentBatchFile.objects.filter(referencepaymentbatch__name=file_basename).first()
                if found and not found.original_filename:
                    assert isinstance(found, ReferencePaymentBatchFile)
                    found.original_filename = filename
                    found.save(update_fields=["original_filename"])
                    logger.info("Original SVM reference payment batch filename of %s resolved to %s", found, filename)

            if options["delete_old"]:
                obj = ReferencePaymentBatchFile.objects.get(file=strip_media_root(filename))
                logger.info("Deleting %s", obj)
                obj.delete()

            # make sure we haven't processed this file yet
            if is_reference_payment_file_processed(filename, verbose=verbose):
                continue

            logger.info("Importing reference payment batch file %s", filename)
            batches = parse_svm_batches_from_file(filename)
            if options["verbose"]:
                logger.info("%s", pformat(batches))

            time_now = now()
            file = ReferencePaymentBatchFile(original_filename=filename, tag=options["tag"], created=time_now)
            file.save()
            save_or_store_media(file.file, filename)
            file.save(update_fields=["file"])

            for data in batches:
                if options["auto_create_accounts"]:
                    for rec_data in data["records"]:
                        account_number = rec_data.get("account_number")
                        if account_number:
                            get_or_create_bank_account(account_number)

                timing_start = perf_counter()
                batch = create_reference_payment_batch(data, name=file_basename, file=file, created=time_now)
                logger.info("ReferencePaymentBatch %s created in %s", batch, perf_counter() - timing_start)

            logger.info("Marking SVM %s processed", file_basename)
            file.mark_processed()
