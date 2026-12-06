"""R2 shares the existing client; unsupported management calls stay provider-specific."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from minio.error import S3Error

from app.services.studio import temporary_media as media


@pytest.mark.parametrize("endpoint", [
    "account.r2.cloudflarestorage.com",
    "https://account.r2.cloudflarestorage.com",
    "account.eu.r2.cloudflarestorage.com",
])
def test_r2_reuses_client_without_policy_or_versioning_calls(endpoint):
    storage = MagicMock()
    storage.bucket_exists.return_value = True
    with patch.object(media, "get_settings", return_value=SimpleNamespace(minio_endpoint=endpoint)), patch.object(media, "bucket_name", return_value="studio-private"), patch.object(media, "_client", return_value=storage):
        assert media._private_client() is storage
    storage.bucket_exists.assert_called_once_with("studio-private")
    storage.get_bucket_policy.assert_not_called()
    storage.get_bucket_versioning.assert_not_called()


def test_r2_creates_missing_private_bucket_using_existing_s3_api():
    storage = MagicMock()
    storage.bucket_exists.return_value = False
    with patch.object(media, "get_settings", return_value=SimpleNamespace(minio_endpoint="account.r2.cloudflarestorage.com")), patch.object(media, "bucket_name", return_value="studio-private"), patch.object(media, "_client", return_value=storage):
        assert media._private_client() is storage
    storage.make_bucket.assert_called_once_with("studio-private")


@pytest.mark.parametrize("endpoint", ["minio:9000", "s3.amazonaws.com", "account.r2.cloudflarestorage.com.example.org"])
def test_other_providers_do_not_swallow_not_implemented(endpoint):
    storage = MagicMock()
    storage.bucket_exists.return_value = True
    storage.get_bucket_policy.side_effect = S3Error("NotImplemented", "unsupported", None, None, None, None)
    with patch.object(media, "get_settings", return_value=SimpleNamespace(minio_endpoint=endpoint)), patch.object(media, "bucket_name", return_value="studio-private"), patch.object(media, "_client", return_value=storage):
        with pytest.raises(S3Error, match="NotImplemented"):
            media._private_client()


def test_r2_access_denied_still_propagates():
    storage = MagicMock()
    storage.bucket_exists.side_effect = S3Error("AccessDenied", "denied", None, None, None, None)
    with patch.object(media, "get_settings", return_value=SimpleNamespace(minio_endpoint="account.r2.cloudflarestorage.com")), patch.object(media, "bucket_name", return_value="studio-private"), patch.object(media, "_client", return_value=storage):
        with pytest.raises(S3Error, match="AccessDenied"):
            media._private_client()
    storage.make_bucket.assert_not_called()
