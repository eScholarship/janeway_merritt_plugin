"""
Tests for the Janeway Merritt plugin.
"""
import io
import json
import os
import shutil
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZipFile

from django.contrib import admin as django_admin
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import Resolver404, resolve
from django.utils import timezone

from repository.models import Preprint, Repository
from utils import models as utils_models
from utils.testing import helpers

from plugins.merritt import admin as plugin_admin  # noqa: F401 (registers admin)
from plugins.merritt import forms, logic, plugin_settings, urls, views
from plugins.merritt.models import (
    MerrittJobStatus,
    MerrittQueue,
    PreprintMerrittRequests,
    RepoMerrittSettings,
)


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def make_repository(press, short_name="testrepo"):
    return Repository.objects.create(
        press=press,
        name="Test Repository",
        short_name=short_name,
        object_name="Preprint",
        object_name_plural="Preprints",
        domain=f"{short_name}.example.org",
    )


def make_preprint(repository, owner, title="A Test Preprint"):
    return Preprint.objects.create(repository=repository, owner=owner, title=title)


class QuietMixin:
    """The plugin print()s progress messages; swallow them (and keep them
    available as self.stdout for tests that want to look at them)."""

    def setUp(self):
        super().setUp()
        self.stdout = io.StringIO()
        context = redirect_stdout(self.stdout)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)


class MerrittTestBase(QuietMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.owner = helpers.create_user("author@example.org")
        cls.repo = make_repository(cls.press)
        cls.preprint = make_preprint(cls.repo, cls.owner)


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------

class ModelTests(MerrittTestBase):
    def test_repo_settings_str(self):
        settings_obj = RepoMerrittSettings.objects.create(
            repo=self.repo, merritt_collection="my_collection"
        )
        self.assertEqual(str(settings_obj), f"Merritt settings: {self.repo}")

    def test_only_one_settings_object_per_repository(self):
        RepoMerrittSettings.objects.create(repo=self.repo, merritt_collection="a")
        with self.assertRaises(IntegrityError), transaction.atomic():
            RepoMerrittSettings.objects.create(repo=self.repo, merritt_collection="b")

    def test_request_defaults_to_preparing(self):
        req = PreprintMerrittRequests.objects.create(
            preprint=self.preprint, request_date=timezone.now()
        )
        self.assertEqual(req.status, PreprintMerrittRequests.SubmissionStatus.PREP)

    def test_job_status_defaults_to_error(self):
        job = MerrittJobStatus.objects.create(
            job_id="jid-1",
            preprint=self.preprint,
            callback_date=timezone.now(),
            callback_response="{}",
        )
        self.assertEqual(job.status, MerrittJobStatus.JobStatus.ERROR)

    def test_queue_item_defaults_to_waiting(self):
        item = MerrittQueue.objects.create(
            preprint=self.preprint, queue_date=timezone.now()
        )
        self.assertEqual(item.status, MerrittQueue.ItemStatus.WAITING)
        self.assertIsNone(item.completion_date)

    def test_only_one_queue_item_per_preprint(self):
        MerrittQueue.objects.create(preprint=self.preprint, queue_date=timezone.now())
        with self.assertRaises(IntegrityError), transaction.atomic():
            MerrittQueue.objects.create(
                preprint=self.preprint, queue_date=timezone.now()
            )

    def test_deleting_preprint_removes_queue_item_but_keeps_history(self):
        MerrittQueue.objects.create(preprint=self.preprint, queue_date=timezone.now())
        req = PreprintMerrittRequests.objects.create(
            preprint=self.preprint, request_date=timezone.now()
        )
        job = MerrittJobStatus.objects.create(
            job_id="jid-1",
            preprint=self.preprint,
            callback_date=timezone.now(),
            callback_response="{}",
        )

        self.preprint.delete()

        self.assertEqual(MerrittQueue.objects.count(), 0)
        req.refresh_from_db()
        job.refresh_from_db()
        self.assertIsNone(req.preprint)
        self.assertIsNone(job.preprint)


# --------------------------------------------------------------------------
# PreprintToMerritt.process
# --------------------------------------------------------------------------

class ProcessTests(MerrittTestBase):
    ZIP_PATH = "/tmp/merritt/1.zip"

    def setUp(self):
        super().setUp()
        self.reposetting = RepoMerrittSettings.objects.create(
            repo=self.repo, merritt_collection="my_collection"
        )

        zip_patcher = patch.object(logic, "ZipForPreprint")
        merritt_patcher = patch.object(logic, "MerrittForPreprint")
        self.zip_cls = zip_patcher.start()
        self.merritt_cls = merritt_patcher.start()
        self.addCleanup(zip_patcher.stop)
        self.addCleanup(merritt_patcher.stop)
        self.zip_cls.return_value.createZip.return_value = self.ZIP_PATH

    def run_process(self):
        logic.PreprintToMerritt(self.preprint, self.reposetting).process()

    def test_successful_run_sends_zip_and_marks_request_sent(self):
        self.run_process()

        request = PreprintMerrittRequests.objects.get(preprint=self.preprint)
        self.assertEqual(request.status, PreprintMerrittRequests.SubmissionStatus.SENT)
        self.assertIsNotNone(request.request_date)

        self.zip_cls.assert_called_once_with(self.preprint, self.repo)
        self.merritt_cls.assert_called_once_with(
            self.preprint, "my_collection", self.ZIP_PATH, request
        )
        self.merritt_cls.return_value.sendRequest.assert_called_once_with()

    def test_temp_files_are_cleared_after_success(self):
        self.run_process()
        self.zip_cls.clearTmp.assert_called_once_with()

    def test_queue_item_is_created_and_left_processing(self):
        # The item only becomes COMPLETED/ERROR when Merritt calls back.
        self.run_process()
        item = MerrittQueue.objects.get(preprint=self.preprint)
        self.assertEqual(item.status, MerrittQueue.ItemStatus.PROCESSING)

    def test_existing_queue_item_is_reused(self):
        MerrittQueue.objects.create(
            preprint=self.preprint,
            queue_date=timezone.now() - timedelta(days=1),
            status=MerrittQueue.ItemStatus.WAITING,
        )
        self.run_process()
        self.assertEqual(MerrittQueue.objects.filter(preprint=self.preprint).count(), 1)
        self.assertEqual(
            MerrittQueue.objects.get(preprint=self.preprint).status,
            MerrittQueue.ItemStatus.PROCESSING,
        )

    def test_each_run_creates_a_new_request_record(self):
        self.run_process()
        self.run_process()
        self.assertEqual(
            PreprintMerrittRequests.objects.filter(preprint=self.preprint).count(), 2
        )

    def test_zip_failure_is_recorded_and_reraised(self):
        self.zip_cls.return_value.createZip.side_effect = Exception("zip failed")

        with self.assertRaisesRegex(Exception, "zip failed"):
            self.run_process()

        request = PreprintMerrittRequests.objects.get(preprint=self.preprint)
        self.assertEqual(
            request.status, PreprintMerrittRequests.SubmissionStatus.PREP_ERROR
        )
        self.assertEqual(request.response, "zip failed")
        self.merritt_cls.assert_not_called()

    def test_send_failure_is_recorded_and_reraised(self):
        self.merritt_cls.return_value.sendRequest.side_effect = Exception(
            "connection refused"
        )

        with self.assertRaisesRegex(Exception, "connection refused"):
            self.run_process()

        request = PreprintMerrittRequests.objects.get(preprint=self.preprint)
        self.assertEqual(
            request.status, PreprintMerrittRequests.SubmissionStatus.SEND_ERROR
        )
        self.assertEqual(request.response, "connection refused")

    def test_failure_leaves_queue_item_processing_and_temp_files_in_place(self):
        # Documents current behaviour: on error the queue item is not moved to
        # ERROR and clearTmp() is not called, so the item looks "in progress"
        # forever and the temp folder is left behind.
        self.zip_cls.return_value.createZip.side_effect = Exception("zip failed")
        with self.assertRaises(Exception):
            self.run_process()

        item = MerrittQueue.objects.get(preprint=self.preprint)
        self.assertEqual(item.status, MerrittQueue.ItemStatus.PROCESSING)
        self.zip_cls.clearTmp.assert_not_called()


# --------------------------------------------------------------------------
# ZipForPreprint
# --------------------------------------------------------------------------

class ZipForPreprintTests(QuietMixin, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

        # The plugin builds paths with plain string concatenation, so
        # MERRITT_TMP has to end with a slash.
        self.merritt_tmp = os.path.join(self.root, "merritt_tmp") + "/"
        override = override_settings(MERRITT_TMP=self.merritt_tmp)
        override.enable()
        self.addCleanup(override.disable)

        self.source_dir = os.path.join(self.root, "files")
        os.makedirs(self.source_dir)
        with open(os.path.join(self.source_dir, "article.pdf"), "wb") as f:
            f.write(b"%PDF-fake")

        self.preprint = SimpleNamespace(
            id=42,
            current_version=SimpleNamespace(file=SimpleNamespace(file="article.pdf")),
        )
        self.repo = SimpleNamespace(
            short_name="myrepo", domain="myrepo.example.org"
        )

    def make_zipper(self):
        zipper = logic.ZipForPreprint(self.preprint, self.repo)
        # The class hard-codes a production path; point it at the temp files.
        zipper.filepath_base = self.source_dir + "/"
        return zipper

    def test_copy_article_copies_file_into_temp_folder(self):
        zipper = self.make_zipper()
        zipper.tmpfolder = os.path.join(self.root, "work")
        os.mkdir(zipper.tmpfolder)

        path = zipper.copyArticle()

        self.assertEqual(path, zipper.tmpfolder + "/article.pdf")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"%PDF-fake")

    def test_generate_metadata_requests_oai_record_and_saves_it(self):
        zipper = self.make_zipper()
        zipper.tmpfolder = os.path.join(self.root, "work")
        os.mkdir(zipper.tmpfolder)

        with patch.object(
            logic.requests, "get", return_value=Mock(text="<oai/>")
        ) as get_mock:
            path = zipper.generateMetadata()

        get_mock.assert_called_once_with(
            "https://myrepo.example.org/api/oai",
            params={
                "verb": "GetRecord",
                "identifier": "oai:myrepo:id:42",
                "metadataPrefix": "jats",
            },
        )
        self.assertEqual(path, f"{zipper.tmpfolder}/meta_42.xml")
        with open(path) as f:
            self.assertEqual(f.read(), "<oai/>")

    def test_create_zip_bundles_article_and_metadata(self):
        zipper = self.make_zipper()

        with patch.object(logic.requests, "get", return_value=Mock(text="<oai/>")):
            zip_path = zipper.createZip()

        self.assertEqual(zip_path, f"{self.merritt_tmp}42.zip")
        self.assertTrue(os.path.exists(zip_path))
        with ZipFile(zip_path) as zf:
            names = zf.namelist()
            self.assertEqual(
                sorted(os.path.basename(n) for n in names),
                ["article.pdf", "meta_42.xml"],
            )
            meta_name = next(n for n in names if n.endswith("meta_42.xml"))
            self.assertEqual(zf.read(meta_name), b"<oai/>")

    def test_create_zip_creates_missing_tmp_root(self):
        self.assertFalse(os.path.exists(self.merritt_tmp))
        with patch.object(logic.requests, "get", return_value=Mock(text="<oai/>")):
            self.make_zipper().createZip()
        self.assertTrue(os.path.isdir(self.merritt_tmp))

    def test_create_zip_empties_stale_working_folder(self):
        stale_dir = f"{self.merritt_tmp}42"
        os.makedirs(stale_dir)
        stale_file = os.path.join(stale_dir, "stale.txt")
        with open(stale_file, "w") as f:
            f.write("left over from a previous run")

        with patch.object(logic.requests, "get", return_value=Mock(text="<oai/>")):
            self.make_zipper().createZip()

        self.assertFalse(os.path.exists(stale_file))

    def test_create_zip_fails_if_article_file_is_missing(self):
        self.preprint.current_version.file.file = "does_not_exist.pdf"
        with patch.object(logic.requests, "get", return_value=Mock(text="<oai/>")):
            with self.assertRaises(FileNotFoundError):
                self.make_zipper().createZip()

    def test_clear_tmp_removes_tmp_root(self):
        os.makedirs(f"{self.merritt_tmp}42")
        logic.ZipForPreprint.clearTmp()
        self.assertFalse(os.path.exists(self.merritt_tmp))


# --------------------------------------------------------------------------
# MerrittForPreprint
# --------------------------------------------------------------------------

def author(last_name, first_name):
    return SimpleNamespace(
        account=SimpleNamespace(last_name=last_name, first_name=first_name)
    )


def preprint_with_authors(authors, **extra):
    attrs = {
        "id": 42,
        "title": "A Title",
        "date_published": datetime(2024, 1, 2, 3, 4, 5, tzinfo=dt_timezone.utc),
        "preprintauthor_set": SimpleNamespace(all=lambda: authors),
    }
    attrs.update(extra)
    return SimpleNamespace(**attrs)


class GetCreatorsTests(QuietMixin, SimpleTestCase):
    def creators(self, authors):
        merritt = logic.MerrittForPreprint(
            preprint_with_authors(authors), "col", "x.zip", None
        )
        return merritt.getCreators()

    def test_formats_last_name_and_first_initial(self):
        result = self.creators([author("Smith", "John"), author("Doe", "Anna")])
        self.assertEqual(result, "Smith, J.; Doe, A.")

    def test_author_without_first_name_uses_last_name_only(self):
        self.assertEqual(self.creators([author("Smith", "")]), "Smith")

    def test_author_without_last_name_is_skipped(self):
        result = self.creators([author("", "Ghost"), author("Doe", "Anna")])
        self.assertEqual(result, "Doe, A.")

    def test_no_authors_gives_empty_string(self):
        self.assertEqual(self.creators([]), "")

    def test_six_authors_are_all_listed_without_et_al(self):
        names = ["Ames", "Brown", "Chen", "Diaz", "Evans", "Fox"]
        result = self.creators([author(n, "Pat") for n in names])
        self.assertEqual(
            result,
            "Ames, P.; Brown, P.; Chen, P.; Diaz, P.; Evans, P.; Fox, P.",
        )

    def test_more_than_six_authors_are_truncated_with_et_al(self):
        names = ["Ames", "Brown", "Chen", "Diaz", "Evans", "Fox", "Garcia"]
        result = self.creators([author(n, "Pat") for n in names])
        self.assertEqual(
            result,
            "Ames, P.; Brown, P.; Chen, P.; Diaz, P.; Evans, P.; Fox, P., et al.",
        )


class ExtractIdsTests(QuietMixin, SimpleTestCase):
    def merritt(self):
        return logic.MerrittForPreprint(
            preprint_with_authors([]), "col", "x.zip", None
        )

    def test_prints_batch_and_job_ids(self):
        output = (
            "<bat:batchID>bid-1</bat:batchID>\n"
            "<bat:jobID>jid-2</bat:jobID>\n"
        )
        self.merritt().extractIDs(output)
        self.assertIn("bid-1", self.stdout.getvalue())
        self.assertIn("jid-2", self.stdout.getvalue())

    def test_output_without_ids_raises(self):
        # Documents current behaviour: the ids are only bound if found.
        with self.assertRaises(UnboundLocalError):
            self.merritt().extractIDs("nothing useful here")


@override_settings(
    MERRITT_USER="submitter",
    MERRITT_KEY="secret",
    MERRITT_URL="https://merritt.example.org/object/update",
)
class SendRequestTests(QuietMixin, TestCase):
    def setUp(self):
        super().setUp()
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.zip_path = os.path.join(root, "42.zip")
        with open(self.zip_path, "wb") as f:
            f.write(b"PK-fake-zip")

        self.preprint = preprint_with_authors(
            [author("Smith", "John")], title="Hello, World: A Test!"
        )
        self.request_record = PreprintMerrittRequests.objects.create(
            request_date=timezone.now()
        )

    def send(self, response_text="<response/>"):
        merritt = logic.MerrittForPreprint(
            self.preprint, "my_collection", self.zip_path, self.request_record
        )
        with patch.object(
            logic.requests, "post", return_value=Mock(text=response_text)
        ) as post_mock:
            merritt.sendRequest()
        # sendRequest leaves the zip open; close it so the test is tidy.
        post_mock.call_args.kwargs["files"]["file"].close()
        return post_mock

    def test_posts_to_merritt_with_credentials(self):
        post_mock = self.send()

        post_mock.assert_called_once()
        args, kwargs = post_mock.call_args
        self.assertEqual(args, ("https://merritt.example.org/object/update",))
        self.assertEqual(kwargs["auth"], ("submitter", "secret"))

    def test_post_contains_expected_fields(self):
        files = self.send().call_args.kwargs["files"]

        self.assertEqual(files["type"], (None, "container"))
        self.assertEqual(files["submitter"], (None, "submitter"))
        self.assertEqual(files["profile"], (None, "my_collection"))
        self.assertEqual(files["localIdentifier"], (None, 42))
        self.assertEqual(files["creator"], (None, "Smith, J."))
        self.assertEqual(files["date"], (None, str(self.preprint.date_published)))
        self.assertEqual(files["responseForm"], (None, "xml"))
        self.assertEqual(files["notificationFormat"], (None, "json"))

    def test_title_is_stripped_of_punctuation(self):
        files = self.send().call_args.kwargs["files"]
        self.assertEqual(files["title"], (None, "Hello World A Test"))

    def test_request_detail_and_response_are_saved(self):
        self.send(response_text="<response>ok</response>")

        self.request_record.refresh_from_db()
        self.assertEqual(self.request_record.response, "<response>ok</response>")
        self.assertIn("my_collection", self.request_record.request_detail)

    def test_network_error_propagates(self):
        merritt = logic.MerrittForPreprint(
            self.preprint, "my_collection", self.zip_path, self.request_record
        )
        with patch.object(
            logic.requests, "post", side_effect=ConnectionError("down")
        ):
            with self.assertRaises(ConnectionError):
                merritt.sendRequest()


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------

class ManagerViewTests(SimpleTestCase):
    def test_renders_manager_template_with_dummy_form(self):
        request = RequestFactory().get("/manager/")
        with patch.object(
            views, "render", return_value=HttpResponse("ok")
        ) as render_mock:
            response = views.merritt_manager(request)

        self.assertEqual(response.status_code, 200)
        args = render_mock.call_args[0]
        self.assertIs(args[0], request)
        self.assertEqual(args[1], "merritt/manager.html")
        self.assertIsInstance(args[2]["form"], forms.DummyManagerForm)


class CallbackTests(MerrittTestBase):
    JOB_ID = "jid-aaa-bbb-ccc-ddd-eee"

    def setUp(self):
        super().setUp()
        self.queue_item = MerrittQueue.objects.create(
            preprint=self.preprint,
            queue_date=timezone.now(),
            status=MerrittQueue.ItemStatus.PROCESSING,
        )
        self.sent_request = PreprintMerrittRequests.objects.create(
            preprint=self.preprint,
            request_date=timezone.now(),
            status=PreprintMerrittRequests.SubmissionStatus.SENT,
        )

    # -- utilities ---------------------------------------------------------

    def body(self, status="COMPLETED", job_id=None, preprint_id=None):
        return {
            "job:jobState": {
                "job:jobID": job_id or self.JOB_ID,
                "job:localID": str(preprint_id or self.preprint.id),
                "job:jobStatus": status,
            }
        }

    def post(self, body=None, raw=None, url_job_id=None):
        payload = raw if raw is not None else json.dumps(body)
        job_id = url_job_id or self.JOB_ID
        request = RequestFactory().post(
            f"/mc/{job_id}", data=payload, content_type="application/json"
        )
        return views.merritt_callback(request, job_id)

    def assert_success_recorded(self):
        job = MerrittJobStatus.objects.get(pk=self.JOB_ID)
        self.queue_item.refresh_from_db()
        self.sent_request.refresh_from_db()

        self.assertEqual(job.status, MerrittJobStatus.JobStatus.COMPLETED)
        self.assertEqual(job.preprint_id, self.preprint.id)
        self.assertIsNotNone(job.callback_date)
        self.assertEqual(self.queue_item.status, MerrittQueue.ItemStatus.COMPLETED)
        self.assertIsNotNone(self.queue_item.completion_date)
        self.assertEqual(
            self.sent_request.status, PreprintMerrittRequests.SubmissionStatus.DONE
        )

    # -- happy paths -------------------------------------------------------

    def test_completed_callback_marks_everything_done(self):
        response = self.post(self.body("COMPLETED"))
        self.assertEqual(response.status_code, 200)
        self.assert_success_recorded()

    def test_consumed_status_also_counts_as_success(self):
        response = self.post(self.body("CONSUMED"))
        self.assertEqual(response.status_code, 200)
        self.assert_success_recorded()

    def test_failed_callback_marks_everything_as_error(self):
        response = self.post(self.body("FAILED"))
        self.assertEqual(response.status_code, 200)

        job = MerrittJobStatus.objects.get(pk=self.JOB_ID)
        self.queue_item.refresh_from_db()
        self.sent_request.refresh_from_db()
        self.assertEqual(job.status, MerrittJobStatus.JobStatus.ERROR)
        self.assertEqual(self.queue_item.status, MerrittQueue.ItemStatus.ERROR)
        self.assertIsNotNone(self.queue_item.completion_date)
        self.assertEqual(
            self.sent_request.status, PreprintMerrittRequests.SubmissionStatus.ERROR
        )

    def test_full_callback_body_is_stored(self):
        body = self.body("COMPLETED")
        self.post(body)
        job = MerrittJobStatus.objects.get(pk=self.JOB_ID)
        self.assertEqual(json.loads(job.callback_response), body)

    def test_only_the_latest_sent_request_is_updated(self):
        older = PreprintMerrittRequests.objects.create(
            preprint=self.preprint,
            request_date=timezone.now() - timedelta(days=2),
            status=PreprintMerrittRequests.SubmissionStatus.SENT,
        )
        # A newer request that never made it to Merritt must be ignored.
        failed = PreprintMerrittRequests.objects.create(
            preprint=self.preprint,
            request_date=timezone.now() + timedelta(minutes=5),
            status=PreprintMerrittRequests.SubmissionStatus.SEND_ERROR,
        )

        self.post(self.body("COMPLETED"))

        for obj in (older, failed, self.sent_request):
            obj.refresh_from_db()
        self.assertEqual(
            self.sent_request.status, PreprintMerrittRequests.SubmissionStatus.DONE
        )
        self.assertEqual(
            older.status, PreprintMerrittRequests.SubmissionStatus.SENT
        )
        self.assertEqual(
            failed.status, PreprintMerrittRequests.SubmissionStatus.SEND_ERROR
        )

    # -- rejected requests -------------------------------------------------

    def test_get_request_is_forbidden(self):
        request = RequestFactory().get(f"/mc/{self.JOB_ID}")
        response = views.merritt_callback(request, self.JOB_ID)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(MerrittJobStatus.objects.count(), 0)

    def test_job_id_mismatch_is_forbidden_and_changes_nothing(self):
        response = self.post(self.body(job_id="jid-other-other-other-other-other"))

        self.assertEqual(response.status_code, 403)
        self.assertEqual(MerrittJobStatus.objects.count(), 0)
        self.queue_item.refresh_from_db()
        self.sent_request.refresh_from_db()
        self.assertEqual(self.queue_item.status, MerrittQueue.ItemStatus.PROCESSING)
        self.assertEqual(
            self.sent_request.status, PreprintMerrittRequests.SubmissionStatus.SENT
        )

    # -- edge cases that currently raise -----------------------------------
    # These document current behaviour: each would surface as a 500 error
    # because the view does not catch them.

    def test_malformed_json_raises(self):
        with self.assertRaises(json.JSONDecodeError):
            self.post(raw="this is not json")

    def test_body_missing_expected_keys_raises(self):
        with self.assertRaises(KeyError):
            self.post({"unexpected": "shape"})

    def test_callback_for_preprint_not_in_queue_raises(self):
        self.queue_item.delete()
        with self.assertRaises(MerrittQueue.DoesNotExist):
            self.post(self.body("COMPLETED"))

    def test_callback_without_a_sent_request_raises_and_saves_nothing(self):
        self.sent_request.delete()
        with self.assertRaises(AttributeError):
            self.post(self.body("COMPLETED"))
        self.assertEqual(MerrittJobStatus.objects.count(), 0)


# --------------------------------------------------------------------------
# URLs
# --------------------------------------------------------------------------

class UrlTests(SimpleTestCase):
    def test_manager_url(self):
        match = resolve("/manager/", urlconf=urls)
        self.assertEqual(match.func, views.merritt_manager)
        self.assertEqual(match.url_name, "merritt_manager")

    def test_callback_url_captures_job_id(self):
        match = resolve("/mc/jid-aaa-bbb-ccc-ddd-eee", urlconf=urls)
        self.assertEqual(match.func, views.merritt_callback)
        self.assertEqual(match.url_name, "merritt_callback")
        self.assertEqual(match.kwargs, {"job_id": "jid-aaa-bbb-ccc-ddd-eee"})

    def test_callback_url_rejects_malformed_job_ids(self):
        for path in ("/mc/abc", "/mc/jid-a-b-c-d", "/mc/jid-a-b-c-d-e-f", "/mc/"):
            with self.subTest(path=path):
                with self.assertRaises(Resolver404):
                    resolve(path, urlconf=urls)

    def test_manager_url_name_matches_plugin_settings(self):
        match = resolve("/manager/", urlconf=urls)
        self.assertEqual(match.url_name, plugin_settings.MANAGER_URL)


# --------------------------------------------------------------------------
# plugin_settings
# --------------------------------------------------------------------------

class PluginSettingsTests(QuietMixin, TestCase):
    def test_metadata(self):
        self.assertEqual(plugin_settings.SHORT_NAME, "merritt")
        self.assertEqual(plugin_settings.DISPLAY_NAME, "Merritt")
        self.assertTrue(plugin_settings.VERSION)

    def test_install_creates_enabled_plugin(self):
        plugin_settings.install()

        plugin = utils_models.Plugin.objects.get(name=plugin_settings.SHORT_NAME)
        self.assertTrue(plugin.enabled)
        self.assertEqual(plugin.version, plugin_settings.VERSION)
        self.assertEqual(plugin.display_name, plugin_settings.DISPLAY_NAME)
        self.assertIn("installed", self.stdout.getvalue())

    def test_install_is_idempotent(self):
        plugin_settings.install()
        plugin_settings.install()

        self.assertEqual(
            utils_models.Plugin.objects.filter(
                name=plugin_settings.SHORT_NAME
            ).count(),
            1,
        )
        self.assertIn("already installed", self.stdout.getvalue())

    def test_install_upgrades_version_and_display_name(self):
        utils_models.Plugin.objects.create(
            name=plugin_settings.SHORT_NAME,
            enabled=False,
            version="0.0.1",
            display_name="Old name",
        )

        plugin_settings.install()

        plugin = utils_models.Plugin.objects.get(name=plugin_settings.SHORT_NAME)
        self.assertEqual(plugin.version, plugin_settings.VERSION)
        self.assertEqual(plugin.display_name, plugin_settings.DISPLAY_NAME)
        # An upgrade must not silently re-enable a plugin an admin turned off.
        self.assertFalse(plugin.enabled)

    def test_event_and_hook_registration_are_noops(self):
        self.assertIsNone(plugin_settings.register_for_events())
        self.assertIsNone(plugin_settings.hook_registry())


# --------------------------------------------------------------------------
# Admin
# --------------------------------------------------------------------------

class AdminRegistrationTests(SimpleTestCase):
    def test_repo_settings_registered_in_admin(self):
        self.assertIn(RepoMerrittSettings, django_admin.site._registry)