import logging
import os
import traceback
from django.core.management.base import CommandParser
from jutil.admin import admin_log
from jutil.format import strip_media_root, json_dumps
from jbank.files import list_dir_files
from jbank.pain002 import process_pain002_file_content
from jbank.models import PayoutStatus
from jutil.command import SafeCommand

from jbank.services import is_payout_status_file_processed

logger = logging.getLogger(__name__)


class Command(SafeCommand):
    help = "Parses pain.002 payment response .XP files and updates Payout status"

    def add_arguments(self, parser: CommandParser):
        parser.add_argument("path", type=str)
        parser.add_argument("--test", action="store_true")
        parser.add_argument("--verbose", action="store_true")
        parser.add_argument("--suffix", type=str, default="XP")
        parser.add_argument("--set-default-paths", action="store_true")
        parser.add_argument("--ignore-errors", action="store_true")
        parser.add_argument("--ws", type=int)
        parser.add_argument("--force", action="store_true")

    def _set_default_paths(self, options: dict):
        default_path = os.path.abspath(options["path"])
        qs = PayoutStatus.objects.all().filter(file_path="")
        if options["ws"]:
            qs = qs.filter(payout__connection_id=options["ws"])
        objs = list(qs)
        logger.info("Setting default path of %s status updates to %s", len(objs), strip_media_root(default_path))
        for obj in objs:
            assert isinstance(obj, PayoutStatus)
            full_path = os.path.join(default_path, obj.file_name)
            if not os.path.isfile(full_path):
                msg = "Error while updating file path of PayoutStatus id={}: File {} not found".format(obj.pk, full_path)
                if not options["ignore_errors"]:
                    raise Exception(msg)
                logger.error(msg)
                continue
            file_path = strip_media_root(full_path)
            logger.info('PayoutStatus.objects.filter(id=%s).update(file_path="%s")', obj.pk, file_path)
            if not options["test"]:
                PayoutStatus.objects.filter(id=obj.pk).update(file_path=file_path)
                admin_log([obj], 'File path set as "{}" from terminal (parse_xp)'.format(full_path))
        logger.info("Done")

    def do(self, *args, **options):
        if options["set_default_paths"]:
            self._set_default_paths(options)
            return

        verbose = options["verbose"]
        files = list_dir_files(options["path"], "." + options["suffix"])
        for f in files:
            if is_payout_status_file_processed(f, verbose=verbose):
                if not options["force"]:
                    if verbose:
                        logger.info("Skipping existing pain.002 since file name %s", f)
                    continue
                logger.info("Re-processing pain.002 %s", f)
            try:
                logger.info("Importing pain.002 %s", f)
                with open(f, "rb") as fp:
                    pain002 = process_pain002_file_content(fp.read(), f)
                    if verbose:
                        logger.debug("%s", json_dumps(pain002.data))
            except Exception as exc:
                logger.error("Error while processing PayoutStatus id=%s: %s\n%s", f, exc, traceback.format_exc())  # type: ignore
                if not options["ignore_errors"]:
                    raise
