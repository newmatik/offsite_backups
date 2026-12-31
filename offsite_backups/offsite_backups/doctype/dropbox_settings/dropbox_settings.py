# Copyright (c) 2015, Frappe Technologies and contributors
# License: MIT. See LICENSE

import hashlib
import json
import os
import sys
import tempfile
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import dropbox
import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, encode, get_backups_path, get_files_path, get_request_site_address
from frappe.utils.background_jobs import enqueue
from rq.timeouts import JobTimeoutException

from offsite_backups.offsite_backups.offsite_backup_utils import (
	get_chunk_site,
	get_or_create_backup,
	send_email,
)

ignore_list = [".DS_Store"]
DROPBOX_CONTENT_BLOCK_SIZE = 4 * 1024 * 1024
BACKUP_JOB_ID = "offsite-backups-dropbox"
BACKUP_QUEUE = "backup"
BACKUP_TIMEOUT = 12 * 60 * 60
SYNC_STATE_FILENAME = "dropbox-sync-state.json"
BACKUP_STATUS_FILENAME = "dropbox-backup-status.json"
COLLISION_FOLDER_SUFFIX = "-case-collisions"
COLLISION_MANIFEST = "manifest.tsv"


class DropboxSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		app_access_key: DF.Data | None
		app_secret_key: DF.Password | None
		backup_frequency: DF.Literal["", "Daily", "Weekly"]
		dropbox_access_token: DF.Password | None
		dropbox_refresh_token: DF.Password | None
		enabled: DF.Check
		file_backup: DF.Check
		limit_no_of_backups: DF.Check
		no_of_backups: DF.Int
		send_email_for_successful_backup: DF.Check
		send_notifications_to: DF.Data
	# end: auto-generated types

	def onload(self):
		if not self.app_access_key and frappe.conf.dropbox_access_key:
			self.set_onload("dropbox_setup_via_site_config", 1)

	def validate(self):
		if self.enabled and self.limit_no_of_backups and self.no_of_backups < 1:
			frappe.throw(_("Number of DB backups cannot be less than 1"))


@frappe.whitelist()
def take_backup():
	"""Enqueue a Dropbox backup on its dedicated queue."""
	frappe.only_for("System Manager")
	enqueue_dropbox_backup()
	frappe.msgprint(_("Queued for backup. It may take several hours while files are reconciled."))


def enqueue_dropbox_backup():
	"""Enqueue one deduplicated Dropbox backup job."""
	return enqueue(
		"offsite_backups.offsite_backups.doctype.dropbox_settings.dropbox_settings.take_backup_to_dropbox",
		queue=BACKUP_QUEUE,
		timeout=BACKUP_TIMEOUT,
		job_id=f"{frappe.local.site}-{BACKUP_JOB_ID}",
		deduplicate=True,
	)


def take_backups_daily():
	take_backups_if("Daily")


def take_backups_weekly():
	take_backups_if("Weekly")


def take_backups_if(freq):
	if frappe.db.get_single_value("Dropbox Settings", "backup_frequency") == freq:
		enqueue_dropbox_backup()


def take_backup_to_dropbox(retry_count=0, upload_db_backup=True):
	did_not_upload, error_log, summary = [], [], None
	write_backup_status("running", upload_db_backup=upload_db_backup)
	try:
		if not cint(frappe.db.get_single_value("Dropbox Settings", "enabled")):
			write_backup_status("disabled", upload_db_backup=upload_db_backup)
			return

		did_not_upload, error_log, summary = backup_to_dropbox(upload_db_backup)
		if did_not_upload:
			raise RuntimeError(_("Dropbox did not accept {0} files").format(len(did_not_upload)))

		write_backup_status("success", upload_db_backup=upload_db_backup, summary=summary)

		if cint(frappe.db.get_single_value("Dropbox Settings", "send_email_for_successful_backup")):
			send_email(True, "Dropbox", "Dropbox Settings", "send_notifications_to")
	except JobTimeoutException:
		if retry_count < 2:
			args = {
				"retry_count": retry_count + 1,
				"upload_db_backup": False,  # considering till worker timeout db backup is uploaded
			}
			enqueue(
				"offsite_backups.offsite_backups.doctype.dropbox_settings.dropbox_settings.take_backup_to_dropbox",
				queue=BACKUP_QUEUE,
				timeout=BACKUP_TIMEOUT,
				**args,
			)
		else:
			send_email(False, "Dropbox", "Dropbox Settings", "send_notifications_to", "Dropbox job timed out")
		write_backup_status("failed", upload_db_backup=upload_db_backup, error="Dropbox job timed out")
		raise
	except Exception as exc:
		if isinstance(error_log, str):
			error_message = error_log + "\n" + frappe.get_traceback()
		else:
			file_and_error = [" - ".join(f) for f in zip(did_not_upload, error_log, strict=False)]
			error_message = "\n".join(file_and_error) + "\n" + frappe.get_traceback()

		write_backup_status(
			"failed",
			upload_db_backup=upload_db_backup,
			error=str(exc),
			failed_files=did_not_upload,
			summary=summary,
		)
		send_email(False, "Dropbox", "Dropbox Settings", "send_notifications_to", error_message)
		raise


def backup_to_dropbox(upload_db_backup=True):
	# upload database
	dropbox_settings = get_dropbox_settings()
	dropbox_client = get_dropbox_client(dropbox_settings)

	if upload_db_backup:
		filename, site_config = get_or_create_backup()

		upload_and_verify(filename, "/database", dropbox_client)
		upload_and_verify(site_config, "/database", dropbox_client)

		# This Dropbox root contains backups from more than one historic site. Automatic
		# retention is intentionally disabled until backups are stored below a site-specific
		# prefix; deleting by filename from the shared folder could remove another site's DR copy.

	# upload files to files folder
	did_not_upload = []
	error_log = []

	summary = {"folders": {}}
	if dropbox_settings["file_backup"]:
		state = load_sync_state()
		for path, dropbox_folder in (
			(get_files_path(), "/files"),
			(get_files_path(is_private=1), "/private/files"),
		):
			try:
				folder_summary = reconcile_folder(
					path,
					dropbox_folder,
					dropbox_client,
					state,
					did_not_upload,
					error_log,
				)
			finally:
				save_sync_state(state)
			summary["folders"][dropbox_folder] = folder_summary

	return did_not_upload, error_log, summary


def reconcile_folder(path, dropbox_folder, dropbox_client, state, did_not_upload, error_log):
	"""Reconcile regular local files against Dropbox size and content hashes.

	Dropbox compares names without case and in composed Unicode form. Local names it would
	treat as one are kept apart: one file keeps the plain path, every other one goes to
	``collision_folder(dropbox_folder)/<subfolder>/`` under its exact name, and the
	folder's manifest maps each subfolder to that name for the restore.
	"""
	path = Path(path)
	if not path.exists():
		return {"local_files": 0, "remote_files": 0, "uploaded_files": 0, "uploaded_bytes": 0}

	remote_files = {
		dropbox_name_key(entry.name): entry
		for entry in get_uploaded_files_meta(dropbox_folder, dropbox_client)
		if isinstance(entry, dropbox.files.FileMetadata)
	}
	alias_root = collision_folder(dropbox_folder)
	remote_aliases = {
		entry.path_lower[len(alias_root) + 1 :].split("/")[0]: entry
		for entry in get_uploaded_files_meta(alias_root, dropbox_client, recursive=True)
		if isinstance(entry, dropbox.files.FileMetadata)
	}
	local_files = sorted(
		entry
		for entry in path.iterdir()
		if entry.name not in ignore_list and entry.is_file() and not entry.is_symlink()
	)
	counts = {"uploaded_files": 0, "uploaded_bytes": 0, "verified_files": 0, "renamed_files": 0}
	initial_failure_count = len(did_not_upload)

	def current_size_and_hash(filepath):
		stat = filepath.stat()
		state_key = f"{dropbox_folder}/{filepath.name}"
		return stat.st_size, get_local_content_hash(filepath, state_key, stat, state)

	def store(filepath, folder, remote, may_overwrite=True):
		try:
			if folder != dropbox_folder and any(character in filepath.name for character in "\t\r\n"):
				raise ValueError(f"{filepath.name!r} cannot be listed in the collision manifest")
			return sync_file(
				filepath, folder, remote, dropbox_client, counts, current_size_and_hash, may_overwrite
			)
		except Exception:
			record_failure(str(filepath), did_not_upload, error_log)
			return False

	def store_manifest(entries, remote):
		try:
			upload_collision_manifest(entries, alias_root, remote, dropbox_client)
			return True
		except Exception:
			record_failure(f"{alias_root}/{COLLISION_MANIFEST}", did_not_upload, error_log)
			return False

	groups = {}
	for filepath in local_files:
		groups.setdefault(dropbox_name_key(filepath.name), []).append(filepath)

	# A plain path of a group with renamed files is stored only after the manifest, and
	# not over other content while a file of the group has no copy in Dropbox.
	hashes, manifest, deferred = {}, [], []
	case_collisions = 0
	for index, (key, members) in enumerate(sorted(groups.items()), start=1):
		unreadable = []
		for filepath in members:
			try:
				hashes[filepath] = current_size_and_hash(filepath)
			except FileNotFoundError:
				pass  # deleted since the folder was listed
			except Exception:
				record_failure(str(filepath), did_not_upload, error_log)
				unreadable.append(filepath)
		remote = remote_files.get(key)
		keeper = choose_plain_path_file([m for m in members if m in hashes], remote, hashes)
		renamed = [m for m in members if m in hashes and m != keeper]
		if len(members) > 1 or renamed:
			case_collisions += 1
		may_overwrite = True
		for filepath in unreadable:
			subfolder = collision_subfolder(filepath.name)
			if subfolder not in remote_aliases:
				may_overwrite = False
			elif not (remote and remote.name in (filepath.name, unicodedata.normalize("NFC", filepath.name))):
				manifest.append((subfolder, filepath.name))  # its older copy stays listed
		for filepath in renamed:
			subfolder = collision_subfolder(filepath.name)
			stored = store(filepath, f"{alias_root}/{subfolder}", remote_aliases.get(subfolder))
			if stored:
				counts["renamed_files"] += 1
			if stored or subfolder in remote_aliases:
				manifest.append((subfolder, filepath.name))  # a failed file's older copy stays listed
			elif filepath.exists():
				may_overwrite = False
		if keeper:
			# A file moving back from the collision folder stays listed until its plain copy exists.
			subfolder = collision_subfolder(keeper.name)
			entry = (subfolder, keeper.name) if subfolder in remote_aliases else None
			if renamed or unreadable:
				deferred.append((keeper, remote, may_overwrite, entry))
				if entry:
					manifest.append(entry)
			elif not store(keeper, dropbox_folder, remote) and entry:
				manifest.append(entry)
		if index % 100 == 0:
			save_sync_state(state)

	listed = sorted(manifest)
	stored_manifest = (
		store_manifest(listed, remote_aliases.get(COLLISION_MANIFEST)) if listed or remote_aliases else True
	)
	for keeper, remote, may_overwrite, entry in deferred:
		if store(keeper, dropbox_folder, remote, may_overwrite and stored_manifest) and entry:
			manifest.remove(entry)
	if stored_manifest and sorted(manifest) != listed:
		store_manifest(sorted(manifest), None)

	return {
		"local_files": len(local_files),
		"remote_files": len(remote_files),
		**counts,
		"case_collisions": case_collisions,
		"failed_files": len(did_not_upload) - initial_failure_count,
	}


def dropbox_name_key(name):
	"""Return a name as Dropbox compares it: composed (NFC) and without case."""
	return unicodedata.normalize("NFC", name).casefold()


def collision_folder(dropbox_folder):
	"""Return the sibling folder that holds files Dropbox cannot keep under their plain name."""
	return f"{dropbox_folder}{COLLISION_FOLDER_SUFFIX}"


def collision_subfolder(name):
	"""Return a stable, lowercase subfolder for one exact local name."""
	return hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def choose_plain_path_file(members, remote, hashes):
	"""Pick the one file of a name group that may use the plain Dropbox path, or None.

	Dropbox keeps a name's case as first created, so only a file whose name the entry
	there shows (exactly, or composed) may use it. With no entry, a composed name is
	preferred, as Dropbox shows names composed. A file Dropbox already holds wins.
	"""
	if remote is None:
		tiers = [[m for m in members if m.name == unicodedata.normalize("NFC", m.name)], members]
	else:
		tiers = [
			[m for m in members if m.name == remote.name],
			[m for m in members if unicodedata.normalize("NFC", m.name) == remote.name],
		]
	for tier in tiers:
		if tier:
			return next((m for m in tier if matches(remote, hashes[m])), tier[0])
	return None


def matches(remote, size_and_hash):
	"""Whether a Dropbox entry holds a file of this size and content hash."""
	size, content_hash = size_and_hash
	return bool(remote) and int(remote.size) == size and remote.content_hash == content_hash


def sync_file(filepath, folder, remote, dropbox_client, counts, current_size_and_hash, may_overwrite=True):
	"""Store one file in a Dropbox folder unless the entry there holds it; False if it is gone."""
	try:
		size_and_hash = current_size_and_hash(filepath)
	except FileNotFoundError:
		return False
	if matches(remote, size_and_hash):
		counts["verified_files"] += 1
		return True
	if remote and not may_overwrite:
		raise RuntimeError(f"Kept {filepath.name}: another file of its name group has no copy yet")
	upload_and_verify(filepath, folder, dropbox_client, expected_hash=size_and_hash[1])
	counts["uploaded_files"] += 1
	counts["uploaded_bytes"] += size_and_hash[0]
	return True


def record_failure(name, did_not_upload, error_log):
	"""Note a file that did not reach Dropbox; a job timeout still ends the job."""
	if isinstance(sys.exc_info()[1], JobTimeoutException):
		raise
	did_not_upload.append(name)
	error_log.append(frappe.get_traceback())


def upload_collision_manifest(manifest, alias_root, remote, dropbox_client):
	"""Upload the subfolder-to-name list of a collision folder when it changed."""
	content = "folder\tname\n" + "".join(f"{sub}\t{name}\n" for sub, name in sorted(manifest))
	with tempfile.TemporaryDirectory() as directory:
		manifest_path = Path(directory) / COLLISION_MANIFEST
		manifest_path.write_bytes(content.encode("utf-8", "surrogateescape"))
		size_and_hash = (manifest_path.stat().st_size, dropbox_content_hash(manifest_path))
		if not matches(remote, size_and_hash):
			upload_and_verify(manifest_path, alias_root, dropbox_client, expected_hash=size_and_hash[1])


def get_local_content_hash(filepath, state_key, stat, state):
	"""Return a cached Dropbox content hash for an unchanged local file."""
	cached = state["files"].get(state_key)
	if cached and cached.get("size") == stat.st_size and cached.get("mtime_ns") == stat.st_mtime_ns:
		return cached["content_hash"]

	content_hash = dropbox_content_hash(filepath)
	state["files"][state_key] = {
		"size": stat.st_size,
		"mtime_ns": stat.st_mtime_ns,
		"content_hash": content_hash,
	}
	return content_hash


def dropbox_content_hash(filepath):
	"""Calculate the block-composed content hash defined by Dropbox."""
	overall = hashlib.sha256()
	with open(encode(str(filepath)), "rb") as source:
		while block := source.read(DROPBOX_CONTENT_BLOCK_SIZE):
			overall.update(hashlib.sha256(block).digest())
	return overall.hexdigest()


def upload_and_verify(filename, folder, dropbox_client, expected_hash=None):
	"""Upload one file and verify Dropbox returned its exact size and hash."""
	filename = Path(filename)
	expected_hash = expected_hash or dropbox_content_hash(filename)
	metadata = upload_file_to_dropbox(str(filename), folder, dropbox_client)
	if (
		not metadata
		or int(metadata.size) != filename.stat().st_size
		or metadata.content_hash != expected_hash
	):
		raise RuntimeError(f"Dropbox content verification failed for {filename.name}")
	return metadata


def upload_file_to_dropbox(filename, folder, dropbox_client):
	"""Upload a file in chunks and return Dropbox metadata."""
	if not os.path.exists(filename):
		raise FileNotFoundError("Backup source file does not exist")

	create_folder_if_not_exists(folder, dropbox_client)
	file_size = os.path.getsize(encode(filename))
	chunk_size = get_chunk_site(file_size)

	mode = dropbox.files.WriteMode.overwrite

	path = f"{folder}/{os.path.basename(filename)}"

	try:
		with open(encode(filename), "rb") as f:
			if file_size <= chunk_size:
				return dropbox_client.files_upload(f.read(), path, mode)
			else:
				upload_session_start_result = dropbox_client.files_upload_session_start(f.read(chunk_size))
				cursor = dropbox.files.UploadSessionCursor(
					session_id=upload_session_start_result.session_id, offset=f.tell()
				)
				commit = dropbox.files.CommitInfo(path=path, mode=mode)

				while f.tell() < file_size:
					if (file_size - f.tell()) <= chunk_size:
						return dropbox_client.files_upload_session_finish(f.read(chunk_size), cursor, commit)
					else:
						dropbox_client.files_upload_session_append(
							f.read(chunk_size), cursor.session_id, cursor.offset
						)
						cursor.offset = f.tell()
	except dropbox.exceptions.ApiError as e:
		if isinstance(e.error, dropbox.files.UploadError):
			error = f"File Path: {path}\n"
			error += frappe.get_traceback()
			frappe.log_error(error)
		raise


def create_folder_if_not_exists(folder, dropbox_client):
	try:
		dropbox_client.files_get_metadata(folder)
	except dropbox.exceptions.ApiError as e:
		# folder not found
		if isinstance(e.error, dropbox.files.GetMetadataError):
			dropbox_client.files_create_folder(folder)
		else:
			raise


def get_uploaded_files_meta(dropbox_folder, dropbox_client, recursive=False):
	try:
		response = dropbox_client.files_list_folder(dropbox_folder, recursive=recursive)
		entries = list(response.entries)
		while response.has_more:
			response = dropbox_client.files_list_folder_continue(response.cursor)
			entries.extend(response.entries)
		return entries
	except dropbox.exceptions.ApiError as e:
		# folder not found
		if isinstance(e.error, dropbox.files.ListFolderError):
			return []
		raise


def load_sync_state():
	"""Load resumable local Dropbox hash state."""
	path = Path(get_backups_path()) / SYNC_STATE_FILENAME
	try:
		state = json.loads(path.read_text())
		if state.get("version") == 1 and isinstance(state.get("files"), dict):
			return state
	except (OSError, ValueError, TypeError):
		pass
	return {"version": 1, "files": {}}


def save_sync_state(state):
	"""Persist resumable local Dropbox hash state atomically."""
	write_private_json(Path(get_backups_path()) / SYNC_STATE_FILENAME, state)


def write_backup_status(status, **details):
	"""Persist a machine-readable, secret-free backup result atomically."""
	payload = {
		"version": 1,
		"site": frappe.local.site,
		"status": status,
		"updated_at": datetime.now(UTC).isoformat(),
		**details,
	}
	write_private_json(Path(get_backups_path()) / BACKUP_STATUS_FILENAME, payload)


def write_private_json(path, payload):
	"""Write a root-private JSON file via atomic replacement."""
	path.parent.mkdir(parents=True, exist_ok=True)
	temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
	try:
		with open(temporary, "w", encoding="utf-8") as output:
			json.dump(payload, output, indent=2, sort_keys=True)
			output.write("\n")
		os.chmod(temporary, 0o600)
		os.replace(temporary, path)
	finally:
		if temporary.exists():
			temporary.unlink()


def get_dropbox_client(dropbox_settings):
	dropbox_client = dropbox.Dropbox(
		oauth2_access_token=dropbox_settings["access_token"],
		oauth2_refresh_token=dropbox_settings["refresh_token"],
		app_key=dropbox_settings["app_key"],
		app_secret=dropbox_settings["app_secret"],
		timeout=None,
	)

	# checking if the access token has expired
	dropbox_client.files_list_folder("")
	if dropbox_settings["access_token"] != dropbox_client._oauth2_access_token:
		set_dropbox_token(dropbox_client._oauth2_access_token)

	return dropbox_client


def get_dropbox_settings(redirect_uri=False):
	# NOTE: access token is kept for legacy dropbox apps
	settings = frappe.get_doc("Dropbox Settings")
	app_details = {
		"app_key": settings.app_access_key or frappe.conf.dropbox_access_key,
		"app_secret": settings.get_password(fieldname="app_secret_key", raise_exception=False)
		if settings.app_secret_key
		else frappe.conf.dropbox_secret_key,
		"refresh_token": settings.get_password("dropbox_refresh_token", raise_exception=False),
		"access_token": settings.get_password("dropbox_access_token", raise_exception=False),
		"file_backup": settings.file_backup,
		"no_of_backups": settings.no_of_backups if settings.limit_no_of_backups else None,
	}

	if redirect_uri:
		app_details.update(
			{
				"redirect_uri": get_request_site_address(True)
				+ "/api/method/offsite_backups.offsite_backups.doctype.dropbox_settings.dropbox_settings.dropbox_auth_finish"
			}
		)

	if not (app_details["app_key"] and app_details["app_secret"]):
		raise Exception(_("Please set Dropbox access keys in site config or doctype"))

	return app_details


def delete_older_backups(dropbox_client, folder_path, to_keep):
	res = dropbox_client.files_list_folder(path=folder_path)
	files = [f for f in res.entries if isinstance(f, dropbox.files.FileMetadata) and "sql" in f.name]

	if len(files) <= to_keep:
		return

	files.sort(key=lambda item: item.client_modified, reverse=True)
	for f in files[to_keep:]:
		dropbox_client.files_delete(os.path.join(folder_path, f.name))


@frappe.whitelist()
def get_dropbox_authorize_url():
	app_details = get_dropbox_settings(redirect_uri=True)
	dropbox_oauth_flow = dropbox.DropboxOAuth2Flow(
		consumer_key=app_details["app_key"],
		redirect_uri=app_details["redirect_uri"],
		session={},
		csrf_token_session_key="dropbox-auth-csrf-token",
		consumer_secret=app_details["app_secret"],
		token_access_type="offline",
	)

	auth_url = dropbox_oauth_flow.start()

	return {"auth_url": auth_url, "args": parse_qs(urlparse(auth_url).query)}


@frappe.whitelist()
def dropbox_auth_finish():
	frappe.only_for("System Manager")
	app_details = get_dropbox_settings(redirect_uri=True)
	callback = frappe.form_dict
	close = '<p class="text-muted">' + _("Please close this window") + "</p>"

	if not callback.state or not callback.code:
		frappe.respond_as_web_page(
			_("Dropbox Setup"),
			_("Illegal Access Token. Please try again") + close,
			indicator_color="red",
			http_status_code=frappe.AuthenticationError.http_status_code,
		)
		return

	dropbox_oauth_flow = dropbox.DropboxOAuth2Flow(
		consumer_key=app_details["app_key"],
		redirect_uri=app_details["redirect_uri"],
		session={"dropbox-auth-csrf-token": callback.state},
		csrf_token_session_key="dropbox-auth-csrf-token",
		consumer_secret=app_details["app_secret"],
	)

	token = dropbox_oauth_flow.finish({"state": callback.state, "code": callback.code})
	set_dropbox_token(token.access_token, token.refresh_token)

	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = "/app/dropbox-settings"


def set_dropbox_token(access_token, refresh_token=None):
	# NOTE: used doc object instead of db.set_value so that password field is set properly
	dropbox_settings = frappe.get_single("Dropbox Settings")
	dropbox_settings.dropbox_access_token = access_token
	if refresh_token:
		dropbox_settings.dropbox_refresh_token = refresh_token

	dropbox_settings.save()

	frappe.db.commit()
