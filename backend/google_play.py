"""Isolated Google Play Android Publisher v3 client and explicit no-network mock."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from pathlib import Path
from typing import Any

from backend.settings import settings

ANDROID_PUBLISHER_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
MUTATING_OPERATIONS = {
    "edit creation",
    "edit deletion",
    "edit commit",
    "bundle upload",
    "listing update",
    "image upload",
    "track update",
}


def _stream_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class GooglePlayError(RuntimeError):
    def __init__(self, code: str, message: str, *, outcome_unknown: bool = False):
        super().__init__(message)
        self.code = code
        self.outcome_unknown = outcome_unknown


class MockGooglePlayClient:
    """Deterministic simulated adapter. This object never imports auth or calls HTTP."""

    simulated = True

    def __init__(self, package_name: str):
        self.package_name = package_name

    def create_edit(self) -> dict:
        return {
            "id": f"mock-edit-{secrets.token_hex(8)}",
            "expiryTimeSeconds": None,
            "simulated": True,
        }

    def get_edit(self, edit_id: str) -> dict:
        return {"id": edit_id, "expiryTimeSeconds": None, "simulated": True}

    def delete_edit(self, edit_id: str) -> dict:
        return {"deleted": True, "edit_id": edit_id, "simulated": True}

    def validate_edit(self, edit_id: str) -> dict:
        return {
            "valid": True,
            "simulated": True,
            "message": "Mock validation only; Google Play has not validated this edit.",
        }

    def commit_edit(self, edit_id: str, *, changes_not_sent_for_review: bool = False) -> dict:
        return {
            "id": edit_id,
            "committed": True,
            "simulated": True,
            "changesNotSentForReview": changes_not_sent_for_review,
        }

    def tracks(self, edit_id: str) -> list[dict]:
        return [
            {"track": key, "releases": [], "simulated": True}
            for key in ("internal", "closed", "open", "production")
        ]

    def listings(self, edit_id: str) -> list[dict]:
        return [
            {
                "language": "en-US",
                "title": "Simulated listing",
                "shortDescription": "",
                "fullDescription": "",
                "simulated": True,
            }
        ]

    def get_listing(self, edit_id: str, locale: str) -> dict:
        return {
            "language": locale,
            "title": "Simulated listing",
            "shortDescription": "",
            "fullDescription": "",
            "simulated": True,
        }

    def bundles(self, edit_id: str) -> list[dict]:
        return [{"versionCode": 1, "simulated": True}]

    def upload_bundle(self, edit_id: str, path: Path) -> dict:
        digest = _stream_sha256(path)
        return {"versionCode": 0, "sha256": digest, "simulated": True}

    def update_listing(self, edit_id: str, locale: str, fields: dict[str, str]) -> dict:
        return {"language": locale, **fields, "simulated": True}

    def images(self, edit_id: str, locale: str, image_type: str) -> list[dict]:
        return []

    def upload_image(self, edit_id: str, locale: str, image_type: str, path: Path) -> dict:
        return {
            "id": "mock-image",
            "language": locale,
            "imageType": image_type,
            "sha256": _stream_sha256(path),
            "simulated": True,
        }

    def update_track(self, edit_id: str, track_id: str, release: dict) -> dict:
        return {"track": track_id, "releases": [release], "simulated": True}

    def reconcile_track(self, track_id: str) -> dict:
        return {"track": track_id, "releases": [], "simulated": True}


class GooglePlayApiClient:
    """Official google-auth credentials and generated Android Publisher v3 client."""

    simulated = False

    def __init__(
        self, package_name: str, *, credential_reference: str | None = None, before_request=None
    ):
        self.package_name = package_name
        self.credential_reference = credential_reference
        self.before_request = before_request
        self._service: Any | None = None
        self._credential_identity_hash: str | None = None

    @property
    def credential_identity_hash(self) -> str | None:
        return self._credential_identity_hash

    def _api(self):
        if self._service is not None:
            return self._service
        try:
            import google.auth
            import google_auth_httplib2
            import httplib2
            from google.oauth2 import service_account
            from googleapiclient.discovery import build
        except ImportError as exc:
            raise GooglePlayError(
                "client_library_missing", "Google API client libraries are unavailable."
            ) from exc
        try:
            if self.credential_reference == "service_account_file_env":
                if not settings.google_play_credentials_file:
                    raise GooglePlayError(
                        "credential_configuration",
                        "The selected protected credential reference is not configured.",
                    )
                credential_path = (
                    Path(settings.google_play_credentials_file).expanduser().resolve(strict=True)
                )
                if not credential_path.is_file() or credential_path.stat().st_size > 256 * 1024:
                    raise GooglePlayError(
                        "credential_configuration",
                        "Configured service-account reference is not a bounded regular file.",
                    )
                with credential_path.open("r", encoding="utf-8") as source:
                    service_account_email = json.load(source).get("client_email")
                credentials = service_account.Credentials.from_service_account_file(
                    str(credential_path), scopes=[ANDROID_PUBLISHER_SCOPE]
                )
            elif self.credential_reference in (None, "application_default_credentials"):
                credentials, _ = google.auth.default(scopes=[ANDROID_PUBLISHER_SCOPE])
                service_account_email = getattr(
                    credentials, "service_account_email", None
                ) or getattr(credentials, "account", None)
            else:
                raise GooglePlayError(
                    "credential_configuration", "Unsupported credential source was selected."
                )
            if not isinstance(service_account_email, str) or "@" not in service_account_email:
                raise GooglePlayError(
                    "credential_identity_unavailable",
                    "The configured Google credential has no verifiable principal identity.",
                )
            self._credential_identity_hash = hashlib.sha256(
                service_account_email.strip().casefold().encode("utf-8")
            ).hexdigest()
            http = google_auth_httplib2.AuthorizedHttp(
                credentials,
                http=httplib2.Http(timeout=settings.google_play_request_timeout_seconds),
            )
            self._service = build("androidpublisher", "v3", http=http, cache_discovery=False)
            return self._service
        except GooglePlayError:
            raise
        except Exception:  # noqa: BLE001 - authentication libraries expose file paths and vendor details
            raise GooglePlayError(
                "authentication", "Google credentials could not be loaded or refreshed."
            ) from None

    def _execute(self, operation: str, request):
        safe_to_retry = operation in {
            "edit retrieval",
            "track discovery",
            "listing retrieval",
            "image retrieval",
            "bundle history retrieval",
            "release reconciliation",
        }
        for attempt in range(3 if safe_to_retry else 1):
            if self.before_request:
                # A local policy rejection is known to happen before any request is sent.
                self.before_request(self)
            try:
                return request.execute(num_retries=0)
            except Exception as exc:  # noqa: BLE001 - HTTPError types vary across generated API client versions
                response = getattr(exc, "resp", None)
                status = getattr(response, "status", None)
                if (
                    safe_to_retry
                    and attempt < 2
                    and (
                        status == 429
                        or status is None
                        or (isinstance(status, int) and status >= 500)
                    )
                ):
                    time.sleep(0.1 * (2**attempt))
                    continue
                code = (
                    "permission_denied"
                    if status == 403
                    else "not_found"
                    if status == 404
                    else "rate_limited"
                    if status == 429
                    else "network_or_api_error"
                )
                ambiguous = operation in MUTATING_OPERATIONS and (
                    status is None
                    or status in {408, 429}
                    or (isinstance(status, int) and status >= 500)
                )
                raise GooglePlayError(
                    code,
                    f"Google Play {operation} failed (HTTP {status or 'unknown'}).",
                    outcome_unknown=ambiguous,
                ) from None

    def create_edit(self) -> dict:
        return self._execute(
            "edit creation", self._api().edits().insert(packageName=self.package_name, body={})
        )

    def get_edit(self, edit_id: str) -> dict:
        return self._execute(
            "edit retrieval", self._api().edits().get(packageName=self.package_name, editId=edit_id)
        )

    def delete_edit(self, edit_id: str) -> dict:
        return self._execute(
            "edit deletion",
            self._api().edits().delete(packageName=self.package_name, editId=edit_id),
        )

    def validate_edit(self, edit_id: str) -> dict:
        return self._execute(
            "edit validation",
            self._api().edits().validate(packageName=self.package_name, editId=edit_id),
        )

    def commit_edit(self, edit_id: str, *, changes_not_sent_for_review: bool = False) -> dict:
        return self._execute(
            "edit commit",
            self._api()
            .edits()
            .commit(
                packageName=self.package_name,
                editId=edit_id,
                changesNotSentForReview=changes_not_sent_for_review,
                changesInReviewBehavior="ERROR_IF_IN_REVIEW",
            ),
        )

    def tracks(self, edit_id: str) -> list[dict]:
        result = self._execute(
            "track discovery",
            self._api().edits().tracks().list(packageName=self.package_name, editId=edit_id),
        )
        return result.get("tracks", [])

    def application(self) -> dict:
        return self._execute(
            "application retrieval", self._api().applications().get(packageName=self.package_name)
        )

    def listings(self, edit_id: str) -> list[dict]:
        result = self._execute(
            "listing retrieval",
            self._api().edits().listings().list(packageName=self.package_name, editId=edit_id),
        )
        return result.get("listings", [])

    def get_listing(self, edit_id: str, locale: str) -> dict:
        return self._execute(
            "listing retrieval",
            self._api()
            .edits()
            .listings()
            .get(packageName=self.package_name, editId=edit_id, language=locale),
        )

    def bundles(self, edit_id: str) -> list[dict]:
        result = self._execute(
            "bundle history retrieval",
            self._api().edits().bundles().list(packageName=self.package_name, editId=edit_id),
        )
        return result.get("bundles", [])

    def upload_bundle(self, edit_id: str, path: Path) -> dict:
        try:
            from googleapiclient.http import MediaFileUpload

            media = MediaFileUpload(
                str(path),
                mimetype="application/octet-stream",
                resumable=True,
                chunksize=8 * 1024 * 1024,
            )
            request = (
                self._api()
                .edits()
                .bundles()
                .upload(packageName=self.package_name, editId=edit_id, media_body=media)
            )
        except Exception:  # noqa: BLE001 - generated media setup exceptions may include local file details
            raise GooglePlayError(
                "upload_setup", "Google Play bundle upload could not be prepared."
            ) from None
        return self._execute("bundle upload", request)

    def update_listing(self, edit_id: str, locale: str, fields: dict[str, str]) -> dict:
        return self._execute(
            "listing update",
            self._api()
            .edits()
            .listings()
            .patch(packageName=self.package_name, editId=edit_id, language=locale, body=fields),
        )

    def upload_image(self, edit_id: str, locale: str, image_type: str, path: Path) -> dict:
        from googleapiclient.http import MediaFileUpload

        media = MediaFileUpload(
            str(path), mimetype="image/png", resumable=True, chunksize=2 * 1024 * 1024
        )
        request = (
            self._api()
            .edits()
            .images()
            .upload(
                packageName=self.package_name,
                editId=edit_id,
                language=locale,
                imageType=image_type,
                media_body=media,
            )
        )
        return self._execute("image upload", request)

    def images(self, edit_id: str, locale: str, image_type: str) -> list[dict]:
        result = self._execute(
            "image retrieval",
            self._api()
            .edits()
            .images()
            .list(
                packageName=self.package_name, editId=edit_id, language=locale, imageType=image_type
            ),
        )
        return result.get("images", [])

    def update_track(self, edit_id: str, track_id: str, track: dict) -> dict:
        return self._execute(
            "track update",
            self._api()
            .edits()
            .tracks()
            .update(packageName=self.package_name, editId=edit_id, track=track_id, body=track),
        )

    def reconcile_track(self, track_id: str) -> dict:
        parent = f"applications/{self.package_name}/tracks/{track_id}"
        result = self._execute(
            "release reconciliation",
            self._api().applications().tracks().releases().list(parent=parent),
        )
        return {"track": track_id, "releases": result.get("releases", [])}


def make_publisher(
    mode: str, package_name: str, *, credential_reference: str | None = None, before_request=None
):
    if mode == "mock":
        return MockGooglePlayClient(package_name)
    if mode in {"dry_run", "live"}:
        if mode == "dry_run":
            return None
        return GooglePlayApiClient(
            package_name, credential_reference=credential_reference, before_request=before_request
        )
    raise GooglePlayError("invalid_mode", "Unknown Google Play integration mode.")
