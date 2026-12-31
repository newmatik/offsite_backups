# Copyright (c) 2019, Frappe Technologies and Contributors
# License: MIT. See LICENSE
import hashlib
import os
import tempfile
import unicodedata
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import dropbox
from frappe.tests import IntegrationTestCase
from rq.timeouts import JobTimeoutException

from offsite_backups.offsite_backups.doctype.dropbox_settings.dropbox_settings import (
	COLLISION_MANIFEST,
	collision_folder,
	dropbox_content_hash,
	get_uploaded_files_meta,
	reconcile_folder,
	take_backup_to_dropbox,
	upload_file_to_dropbox,
)


class UnitTestDropboxSettings(TestCase):
	"""
	Unit tests for DropboxSettings.
	Use this class for testing individual functions and methods.
	"""

	def test_missing_file_is_not_silently_accepted(self):
		with self.assertRaisesRegex(FileNotFoundError, "Backup source file does not exist"):
			upload_file_to_dropbox("/path/that/does/not/exist", "/files", Mock())

	def test_dropbox_upload_error_is_not_silently_accepted(self):
		dropbox_client = Mock()
		upload_error = dropbox.exceptions.ApiError(
			"request-id",
			dropbox.files.UploadError.content_hash_mismatch,
			"content hash mismatch",
			"en",
		)
		dropbox_client.files_upload.side_effect = upload_error

		with tempfile.NamedTemporaryFile() as backup_file:
			backup_file.write(b"backup contents")
			backup_file.flush()
			with (
				patch("frappe.log_error") as log_error,
				self.assertRaises(dropbox.exceptions.ApiError) as raised,
			):
				upload_file_to_dropbox(backup_file.name, "/files", dropbox_client)

		self.assertIs(raised.exception, upload_error)
		log_error.assert_called_once()

	def test_content_hash_uses_dropbox_block_composition(self):
		with tempfile.NamedTemporaryFile() as source:
			source.write(b"backup contents")
			source.flush()

			self.assertEqual(
				dropbox_content_hash(source.name),
				"af5e8931ebc7dddda299f4b7df6f036783ed77a8fa77c2fd2536e5abf45ed468",
			)

	def test_folder_reconciliation_uses_filesystem_not_file_rows(self):
		with tempfile.TemporaryDirectory() as folder:
			local_file = Path(folder) / "attachment.bin"
			local_file.write_bytes(b"customer attachment")
			state = {"version": 1, "files": {}}
			failed = []
			errors = []

			with (
				patch(
					"offsite_backups.offsite_backups.doctype.dropbox_settings.dropbox_settings.get_uploaded_files_meta",
					return_value=[],
				),
				patch(
					"offsite_backups.offsite_backups.doctype.dropbox_settings.dropbox_settings.upload_and_verify"
				) as upload,
				patch(
					"offsite_backups.offsite_backups.doctype.dropbox_settings.dropbox_settings.save_sync_state"
				),
			):
				summary = reconcile_folder(folder, "/private/files", Mock(), state, failed, errors)

			upload.assert_called_once()
			self.assertEqual(summary["local_files"], 1)
			self.assertEqual(summary["uploaded_files"], 1)
			self.assertFalse(failed)

	def test_remote_listing_follows_all_pages(self):
		client = Mock()
		client.files_list_folder.return_value = Mock(entries=["one"], has_more=True, cursor="next")
		client.files_list_folder_continue.return_value = Mock(entries=["two"], has_more=False)

		self.assertEqual(get_uploaded_files_meta("/files", client), ["one", "two"])
		client.files_list_folder_continue.assert_called_once_with("next")


MODULE = "offsite_backups.offsite_backups.doctype.dropbox_settings.dropbox_settings"


def content_hash_of(data):
	"""Dropbox's content hash of bytes, as dropbox_content_hash computes it for a file."""
	block_size = 4 * 1024 * 1024
	overall = hashlib.sha256()
	for start in range(0, len(data), block_size):
		overall.update(hashlib.sha256(data[start : start + block_size]).digest())
	return overall.hexdigest()


class FakeDropbox:
	"""In-memory Dropbox: names are case-insensitive and come back composed (NFC).

	An upload to a path that matches an existing entry case-insensitively overwrites
	that entry and keeps its first name, as Dropbox does.
	"""

	def __init__(self):
		self.entries = {}  # key -> (display path, bytes)
		self.uploads = []
		self.refused_prefix = None

	@staticmethod
	def key(path):
		return unicodedata.normalize("NFC", path).casefold()

	def put(self, path, data):
		path = unicodedata.normalize("NFC", path)
		display, _ = self.entries.get(self.key(path), (path, None))
		self.entries[self.key(path)] = (display, data)
		return self.metadata(display, data)

	def metadata(self, display, data):
		return dropbox.files.FileMetadata(
			name=display.rsplit("/", 1)[1],
			path_lower=display.lower(),
			path_display=display,
			size=len(data),
			content_hash=content_hash_of(data),
		)

	def read(self, path):
		return self.entries[self.key(path)][1]

	def files_upload(self, data, path, mode):
		if self.refused_prefix and self.key(path).startswith(self.key(self.refused_prefix)):
			raise RuntimeError("upload refused")
		self.uploads.append(path)
		return self.put(path, data)

	def files_get_metadata(self, folder):
		return Mock()

	def files_create_folder(self, folder):
		return Mock()

	def files_list_folder(self, folder, recursive=False):
		prefix = self.key(folder.rstrip("/") + "/")
		entries = []
		for key, (display, data) in sorted(self.entries.items()):
			if not key.startswith(prefix):
				continue
			if recursive or "/" not in key[len(prefix) :]:
				entries.append(self.metadata(display, data))
		return Mock(entries=entries, has_more=False)


def can_hold(folder, *names):
	"""Whether the filesystem keeps these names apart (macOS folds case by default)."""
	for name in names:
		(Path(folder) / name).write_bytes(b"")
	held = len(os.listdir(folder)) == len(names)
	for entry in os.listdir(folder):
		os.unlink(Path(folder) / entry)
	return held


class UnitTestDropboxNameCollisions(TestCase):
	"""Names Dropbox cannot keep apart must still all reach the offsite copy."""

	def reconcile(self, folder, client, state):
		failed, errors = [], []
		with patch(f"{MODULE}.save_sync_state"):
			summary = reconcile_folder(folder, "/private/files", client, state, failed, errors)
		return summary, failed

	def restore(self, client):
		"""Restore as a person would: the folder, then each manifest entry to its name."""
		restored = {}
		for key, (display, data) in client.entries.items():
			if key.startswith("/private/files/"):
				restored[unicodedata.normalize("NFC", display.rsplit("/", 1)[1])] = data
		alias_root = collision_folder("/private/files")
		manifest_key = FakeDropbox.key(f"{alias_root}/{COLLISION_MANIFEST}")
		if manifest_key in client.entries:
			lines = client.entries[manifest_key][1].decode("utf-8").splitlines()
			for line in lines[1:]:
				subfolder, name = line.split("\t")
				stored = [
					data
					for key, (_display, data) in client.entries.items()
					if key.startswith(FakeDropbox.key(f"{alias_root}/{subfolder}/"))
				]
				self.assertEqual(len(stored), 1, line)
				restored[name] = stored[0]
		return restored

	def test_names_differing_only_in_case_both_reach_dropbox(self):
		with tempfile.TemporaryDirectory() as folder:
			if not can_hold(folder, "Invoice.pdf", "invoice.pdf"):
				self.skipTest("this filesystem folds case")
			(Path(folder) / "Invoice.pdf").write_bytes(b"first invoice")
			(Path(folder) / "invoice.pdf").write_bytes(b"second invoice")
			(Path(folder) / "other.pdf").write_bytes(b"other")
			client = FakeDropbox()

			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertFalse(failed)
			self.assertEqual(summary["case_collisions"], 1)
			self.assertEqual(summary["renamed_files"], 1)
			self.assertEqual(
				self.restore(client),
				{"Invoice.pdf": b"first invoice", "invoice.pdf": b"second invoice", "other.pdf": b"other"},
			)
			manifest_upload = f"{collision_folder('/private/files')}/{COLLISION_MANIFEST}"
			for plain_upload in ("/private/files/Invoice.pdf", "/private/files/other.pdf"):
				self.assertLess(client.uploads.index(manifest_upload), client.uploads.index(plain_upload))

	def test_collision_already_under_one_dropbox_name_restores_both(self):
		with tempfile.TemporaryDirectory() as folder:
			if not can_hold(folder, "Report.pdf", "report.pdf"):
				self.skipTest("this filesystem folds case")
			(Path(folder) / "Report.pdf").write_bytes(b"upper")
			(Path(folder) / "report.pdf").write_bytes(b"lower")
			client = FakeDropbox()
			# Today's state: both went to one Dropbox name; it kept the first case, the
			# later upload's content.
			client.put("/private/files/Report.pdf", b"lower")
			state = {"version": 1, "files": {}}

			summary, failed = self.reconcile(folder, client, state)

			self.assertFalse(failed)
			self.assertEqual(summary["uploaded_files"], 2)
			self.assertEqual(self.restore(client), {"Report.pdf": b"upper", "report.pdf": b"lower"})

			client.uploads.clear()
			summary, failed = self.reconcile(folder, client, state)
			self.assertFalse(failed)
			self.assertEqual(summary["uploaded_files"], 0)
			self.assertEqual(summary["verified_files"], 2)
			self.assertEqual(client.uploads, [])

	def test_lone_file_whose_dropbox_name_has_another_case_is_kept_under_its_own(self):
		with tempfile.TemporaryDirectory() as folder:
			(Path(folder) / "scan.pdf").write_bytes(b"current scan")
			client = FakeDropbox()
			client.put("/private/files/SCAN.pdf", b"deleted on the server long ago")

			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertFalse(failed)
			self.assertEqual(summary["renamed_files"], 1)
			self.assertEqual(self.restore(client)["scan.pdf"], b"current scan")
			self.assertEqual(client.read("/private/files/SCAN.pdf"), b"deleted on the server long ago")

	def test_no_collision_writes_no_manifest(self):
		with tempfile.TemporaryDirectory() as folder:
			(Path(folder) / "plain.pdf").write_bytes(b"plain")
			client = FakeDropbox()

			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertFalse(failed)
			self.assertEqual(client.uploads, ["/private/files/plain.pdf"])
			self.assertEqual(summary["case_collisions"], 0)

	def test_decomposed_local_name_matches_composed_remote_name(self):
		name = unicodedata.normalize("NFD", "Prüfbericht.pdf")
		with tempfile.TemporaryDirectory() as folder:
			(Path(folder) / name).write_bytes(b"report")
			client = FakeDropbox()
			client.put("/private/files/" + unicodedata.normalize("NFC", name), b"report")

			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertFalse(failed)
			self.assertEqual(summary["uploaded_files"], 0)
			self.assertEqual(summary["verified_files"], 1)
			self.assertEqual(summary["case_collisions"], 0)

	def test_names_differing_only_in_unicode_form_both_reach_dropbox(self):
		composed = unicodedata.normalize("NFC", "Prüfung.pdf")
		decomposed = unicodedata.normalize("NFD", composed)
		with tempfile.TemporaryDirectory() as folder:
			if not can_hold(folder, composed, decomposed):
				self.skipTest("this filesystem normalises Unicode names")
			(Path(folder) / composed).write_bytes(b"composed")
			(Path(folder) / decomposed).write_bytes(b"decomposed")
			client = FakeDropbox()

			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertFalse(failed)
			self.assertEqual(summary["renamed_files"], 1)
			manifest = client.read(f"{collision_folder('/private/files')}/{COLLISION_MANIFEST}")
			# The composed name keeps the plain path, since that is the form Dropbox shows;
			# the decomposed one is listed in its exact form.
			self.assertEqual(client.read(f"/private/files/{composed}"), b"composed")
			self.assertIn(f"\t{decomposed}\n".encode(), manifest)

	def test_failed_renamed_upload_fails_the_run(self):
		with tempfile.TemporaryDirectory() as folder:
			if not can_hold(folder, "A.txt", "a.txt"):
				self.skipTest("this filesystem folds case")
			(Path(folder) / "A.txt").write_bytes(b"upper")
			(Path(folder) / "a.txt").write_bytes(b"lower")
			client = FakeDropbox()
			client.refused_prefix = collision_folder("/private/files") + "/"

			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertEqual(len(failed), 1)
			self.assertEqual(summary["failed_files"], 1)

	def test_failed_renamed_upload_keeps_the_plain_path_it_would_overwrite(self):
		with tempfile.TemporaryDirectory() as folder:
			if not can_hold(folder, "A.txt", "a.txt"):
				self.skipTest("this filesystem folds case")
			(Path(folder) / "A.txt").write_bytes(b"upper")
			(Path(folder) / "a.txt").write_bytes(b"lower")
			client = FakeDropbox()
			client.put("/private/files/A.txt", b"lower")
			client.refused_prefix = collision_folder("/private/files") + "/"

			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertEqual(sorted(Path(name).name for name in failed), ["A.txt", "a.txt"])
			self.assertEqual(client.read("/private/files/A.txt"), b"lower")

	def test_failed_renamed_upload_keeps_its_older_copy_listed(self):
		with tempfile.TemporaryDirectory() as folder:
			if not can_hold(folder, "A.txt", "a.txt"):
				self.skipTest("this filesystem folds case")
			(Path(folder) / "A.txt").write_bytes(b"upper")
			(Path(folder) / "a.txt").write_bytes(b"lower")
			client = FakeDropbox()
			state = {"version": 1, "files": {}}
			self.reconcile(folder, client, state)
			(Path(folder) / "a.txt").write_bytes(b"lower, changed")
			client.refused_prefix = collision_folder("/private/files") + "/"

			summary, failed = self.reconcile(folder, client, state)

			self.assertEqual([Path(name).name for name in failed], ["a.txt"])
			self.assertEqual(self.restore(client), {"A.txt": b"upper", "a.txt": b"lower"})

	def test_job_timeout_is_not_counted_as_a_failed_file(self):
		with tempfile.TemporaryDirectory() as folder:
			(Path(folder) / "plain.pdf").write_bytes(b"plain")
			client = FakeDropbox()
			client.files_upload = Mock(side_effect=JobTimeoutException("timed out"))

			with self.assertRaises(JobTimeoutException):
				self.reconcile(folder, client, {"version": 1, "files": {}})

	def test_failed_run_keeps_the_summary_in_the_status(self):
		summary = {"folders": {"/private/files": {"renamed_files": 1}}}
		with (
			patch(f"{MODULE}.frappe.db", Mock(get_single_value=Mock(return_value=1))),
			patch(f"{MODULE}.backup_to_dropbox", return_value=(["a.txt"], ["error"], summary)),
			patch(f"{MODULE}.frappe.get_traceback", return_value=""),
			patch(f"{MODULE}.send_email"),
			patch(f"{MODULE}.write_backup_status") as write_status,
			self.assertRaises(RuntimeError),
		):
			take_backup_to_dropbox()

		self.assertEqual(write_status.call_args.args[0], "failed")
		self.assertEqual(write_status.call_args.kwargs["summary"], summary)

	def unreadable(self, filepath):
		if hasattr(os, "geteuid") and os.geteuid() == 0:
			self.skipTest("root reads every file")
		filepath.chmod(0)

	def test_unreadable_lone_file_is_a_failure_not_a_collision(self):
		with tempfile.TemporaryDirectory() as folder:
			(Path(folder) / "plain.pdf").write_bytes(b"plain")
			self.unreadable(Path(folder) / "plain.pdf")
			client = FakeDropbox()

			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertEqual(len(failed), 1)
			self.assertEqual(summary["case_collisions"], 0)

	def test_unreadable_file_with_an_older_copy_does_not_hold_back_its_group(self):
		with tempfile.TemporaryDirectory() as folder:
			if not can_hold(folder, "A.txt", "a.txt"):
				self.skipTest("this filesystem folds case")
			(Path(folder) / "A.txt").write_bytes(b"upper")
			(Path(folder) / "a.txt").write_bytes(b"lower")
			client = FakeDropbox()
			state = {"version": 1, "files": {}}
			self.reconcile(folder, client, state)
			(Path(folder) / "A.txt").write_bytes(b"upper, changed")
			self.unreadable(Path(folder) / "a.txt")

			# Without its cached hash, a.txt has to be read again.
			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertEqual([Path(name).name for name in failed], ["a.txt"])
			self.assertEqual(self.restore(client), {"A.txt": b"upper, changed", "a.txt": b"lower"})

	def test_last_timeout_sends_a_failure_mail(self):
		with (
			patch(f"{MODULE}.frappe.db", Mock(get_single_value=Mock(return_value=1))),
			patch(f"{MODULE}.backup_to_dropbox", side_effect=JobTimeoutException("timed out")),
			patch(f"{MODULE}.enqueue") as enqueue,
			patch(f"{MODULE}.send_email") as send_email,
			patch(f"{MODULE}.write_backup_status"),
			self.assertRaises(JobTimeoutException),
		):
			take_backup_to_dropbox(retry_count=2)

		enqueue.assert_not_called()
		self.assertFalse(send_email.call_args.args[0])

	def test_file_in_the_collision_folder_stays_there(self):
		with tempfile.TemporaryDirectory() as folder:
			(Path(folder) / "scan.pdf").write_bytes(b"current scan")
			client = FakeDropbox()
			client.put("/private/files/SCAN.pdf", b"old")
			state = {"version": 1, "files": {}}
			self.reconcile(folder, client, state)
			del client.entries[FakeDropbox.key("/private/files/SCAN.pdf")]  # removed by hand
			client.uploads.clear()

			summary, failed = self.reconcile(folder, client, state)

			self.assertFalse(failed)
			self.assertEqual(client.uploads, [])
			self.assertEqual(self.restore(client), {"scan.pdf": b"current scan"})

	def test_failed_manifest_holds_back_only_plain_paths_of_its_groups(self):
		with tempfile.TemporaryDirectory() as folder:
			if not can_hold(folder, "A.txt", "a.txt"):
				self.skipTest("this filesystem folds case")
			(Path(folder) / "A.txt").write_bytes(b"upper")
			(Path(folder) / "a.txt").write_bytes(b"lower")
			(Path(folder) / "other.pdf").write_bytes(b"new")
			client = FakeDropbox()
			client.put("/private/files/A.txt", b"lower")
			client.put("/private/files/other.pdf", b"old")
			client.refused_prefix = f"{collision_folder('/private/files')}/{COLLISION_MANIFEST}"

			summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

			self.assertEqual(len(failed), 2)  # the manifest and A.txt, held back
			self.assertEqual(client.read("/private/files/A.txt"), b"lower")
			self.assertEqual(client.read("/private/files/other.pdf"), b"new")

	def test_unreadable_unicode_sibling_keeps_both_copies(self):
		composed = unicodedata.normalize("NFC", "Prüfung.pdf")
		decomposed = unicodedata.normalize("NFD", composed)
		with tempfile.TemporaryDirectory() as folder:
			if not can_hold(folder, composed, decomposed):
				self.skipTest("this filesystem normalises Unicode names")
			(Path(folder) / composed).write_bytes(b"composed")
			(Path(folder) / decomposed).write_bytes(b"decomposed")
			client = FakeDropbox()
			self.reconcile(folder, client, {"version": 1, "files": {}})
			alias_root = collision_folder("/private/files")
			for name in (composed, decomposed):
				self.unreadable(Path(folder) / name)

				summary, failed = self.reconcile(folder, client, {"version": 1, "files": {}})

				self.assertEqual(failed, [str(Path(folder) / name)])
				self.assertEqual(client.read(f"/private/files/{composed}"), b"composed")
				self.assertIn(f"\t{decomposed}\n".encode(), client.read(f"{alias_root}/{COLLISION_MANIFEST}"))
				(Path(folder) / name).chmod(0o600)

	def test_last_timeout_writes_the_status_before_the_mail(self):
		with (
			patch(f"{MODULE}.frappe.db", Mock(get_single_value=Mock(return_value=1))),
			patch(f"{MODULE}.backup_to_dropbox", side_effect=JobTimeoutException("timed out")),
			patch(f"{MODULE}.send_email", side_effect=RuntimeError("no mail account")),
			patch(f"{MODULE}.write_backup_status") as write_status,
			self.assertRaises(RuntimeError),
		):
			take_backup_to_dropbox(retry_count=2)

		self.assertEqual(write_status.call_args.args[0], "failed")


class TestDropboxSettings(IntegrationTestCase):
	pass
