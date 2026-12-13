import os
import unittest
import tempfile
import shutil
from io import BytesIO
from unittest.mock import Mock, patch
import requests
from werkzeug.datastructures import FileStorage
from uuid import uuid4

os.environ["APP_ENV"] = "development"
os.environ["SECRET_KEY"] = "test-only-secret-key-that-is-long-enough"
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["RATELIMIT_STORAGE_URI"] = "memory://"
os.environ["RAZORPAY_KEY_ID"] = "rzp_test_fixture"
os.environ["RAZORPAY_KEY_SECRET"] = "test-only-fixture-secret"
os.environ["RAZORPAY_WEBHOOK_SECRET"] = "test-only-webhook-secret"
os.environ["RAZORPAY_LIVE_PAYMENTS_ENABLED"] = "0"

import app as store


class ProductImageTests(unittest.TestCase):
    def setUp(self):
        store.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        self.upload_directory = tempfile.mkdtemp()
        self.original_upload_folder = store.app.config["UPLOAD_FOLDER"]
        store.app.config["UPLOAD_FOLDER"] = self.upload_directory
        self.client = store.app.test_client()
        self.product_id = None

    def tearDown(self):
        if self.product_id is not None:
            with store.app.app_context():
                product = store.db.session.get(store.Product, self.product_id)
                if product:
                    store.db.session.delete(product)
                    store.db.session.commit()
        store.app.config["UPLOAD_FOLDER"] = self.original_upload_folder
        shutil.rmtree(self.upload_directory, ignore_errors=True)

    def test_png_signature_is_accepted(self):
        upload = FileStorage(
            stream=BytesIO(b"\x89PNG\r\n\x1a\n" + b"test-image-data"),
            filename="pickles.png",
            content_type="image/png",
        )
        self.assertEqual(
            store.validate_image_upload(upload),
            ("image/png", "png", len(b"\x89PNG\r\n\x1a\n" + b"test-image-data")),
        )

    def test_non_image_and_extension_mismatch_are_rejected(self):
        text_upload = FileStorage(
            stream=BytesIO(b"not an image"),
            filename="pickles.png",
            content_type="image/png",
        )
        mismatch_upload = FileStorage(
            stream=BytesIO(b"\xff\xd8\xff" + b"test-image-data"),
            filename="pickles.png",
            content_type="image/png",
        )
        self.assertIsNone(store.validate_image_upload(text_upload))
        self.assertIsNone(store.validate_image_upload(mismatch_upload))

    def test_supabase_upload_returns_public_url(self):
        upload = FileStorage(
            stream=BytesIO(b"\x89PNG\r\n\x1a\n" + b"test-image-data"),
            filename="pickles.png",
            content_type="image/png",
        )
        response = Mock()
        response.raise_for_status.return_value = None
        with (
            patch.object(store, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(store, "SUPABASE_SERVICE_ROLE_KEY", "server-only-key"),
            patch.object(store, "SUPABASE_STORAGE_BUCKET", "product-images"),
            patch.object(store.requests, "post", return_value=response) as post,
        ):
            url, status = store.save_uploaded_image(upload)

        self.assertIsNotNone(url)
        self.assertEqual(status, "stored")
        self.assertTrue(url.startswith(
            "https://example.supabase.co/storage/v1/object/public/product-images/products/"
        ))
        post.assert_called_once()
        self.assertNotIn("server-only-key", post.call_args.args[0])
        call_args, call_kwargs = post.call_args
        self.assertTrue(call_args[0].startswith(
            "https://example.supabase.co/storage/v1/object/product-images/products/"
        ))
        self.assertEqual(call_kwargs["headers"]["apikey"], "server-only-key")
        self.assertEqual(
            call_kwargs["headers"]["Authorization"],
            "Bearer server-only-key",
        )
        self.assertEqual(call_kwargs["headers"]["Content-Type"], "image/png")
        self.assertEqual(call_kwargs["timeout"], (5, 30))
        self.assertEqual(call_kwargs["data"].tell(), 0)

    def test_failed_http_upload_falls_back_locally(self):
        upload = FileStorage(
            stream=BytesIO(b"\x89PNG\r\n\x1a\n" + b"test-image-data"),
            filename="pickles.png",
            content_type="image/png",
        )
        http_error = requests.HTTPError("upload failed")
        http_error.response = Mock(status_code=403)
        with (
            patch.object(store, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(store, "SUPABASE_SERVICE_ROLE_KEY", "server-only-key"),
            patch.object(store, "SUPABASE_STORAGE_BUCKET", "product-images"),
            patch.object(store.requests, "post") as post,
        ):
            post.return_value.raise_for_status.side_effect = http_error
            post.return_value.status_code = 403
            url, status = store.save_uploaded_image(upload)

        self.assertEqual(status, "fallback")
        self.assertRegex(url, r"^[0-9a-f]{32}\.png$")

    def test_consumed_cloud_upload_stream_is_rewound_for_complete_local_fallback(self):
        image_bytes = b"\x89PNG\r\n\x1a\n" + b"complete-image-content"
        upload = FileStorage(
            stream=BytesIO(image_bytes),
            filename="pickles.png",
            content_type="image/png",
        )

        def consume_stream_then_fail(*args, **kwargs):
            kwargs["data"].read()
            raise requests.ConnectionError()

        with (
            patch.object(store, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(store, "SUPABASE_SERVICE_ROLE_KEY", "server-only-key"),
            patch.object(store, "SUPABASE_STORAGE_BUCKET", "product-images"),
            patch.object(
                store.requests,
                "post",
                side_effect=consume_stream_then_fail,
            ),
        ):
            filename, status = store.save_uploaded_image(upload)

        self.assertEqual(status, "fallback")
        with open(os.path.join(self.upload_directory, filename), "rb") as saved_image:
            self.assertEqual(saved_image.read(), image_bytes)

    def test_fallback_rewind_failure_does_not_save_partial_file(self):
        class FailOnFallbackSeek(BytesIO):
            def __init__(self, value):
                super().__init__(value)
                self.seek_count = 0

            def seek(self, offset, whence=0):
                self.seek_count += 1
                if self.seek_count == 4:
                    raise OSError("simulated rewind failure")
                return super().seek(offset, whence)

        upload = FileStorage(
            stream=FailOnFallbackSeek(
                b"\x89PNG\r\n\x1a\n" + b"complete-image-content"
            ),
            filename="pickles.png",
            content_type="image/png",
        )
        with (
            patch.object(store, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(store, "SUPABASE_SERVICE_ROLE_KEY", "server-only-key"),
            patch.object(store, "SUPABASE_STORAGE_BUCKET", "product-images"),
            patch.object(store.requests, "post", side_effect=requests.Timeout),
        ):
            filename, status = store.save_uploaded_image(upload)

        self.assertIsNone(filename)
        self.assertEqual(status, "fallback_failed")
        self.assertEqual(os.listdir(self.upload_directory), [])

    def test_incomplete_local_fallback_is_removed(self):
        image_bytes = b"\x89PNG\r\n\x1a\n" + b"complete-image-content"
        upload = FileStorage(
            stream=BytesIO(image_bytes),
            filename="pickles.png",
            content_type="image/png",
        )

        def save_partial_file(destination):
            with open(destination, "wb") as partial_file:
                partial_file.write(image_bytes[:12])

        with (
            patch.object(store, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(store, "SUPABASE_SERVICE_ROLE_KEY", "server-only-key"),
            patch.object(store, "SUPABASE_STORAGE_BUCKET", "product-images"),
            patch.object(store.requests, "post", side_effect=requests.Timeout),
            patch.object(upload, "save", side_effect=save_partial_file),
        ):
            filename, status = store.save_uploaded_image(upload)

        self.assertIsNone(filename)
        self.assertEqual(status, "fallback_failed")
        self.assertEqual(os.listdir(self.upload_directory), [])

    def test_fallback_cleanup_failure_logs_path_and_reports_failure(self):
        image_bytes = b"\x89PNG\r\n\x1a\n" + b"complete-image-content"
        upload = FileStorage(
            stream=BytesIO(image_bytes),
            filename="pickles.png",
            content_type="image/png",
        )

        def save_partial_file(destination):
            with open(destination, "wb") as partial_file:
                partial_file.write(image_bytes[:12])

        with (
            patch.object(store, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(store, "SUPABASE_SERVICE_ROLE_KEY", "server-only-key"),
            patch.object(store, "SUPABASE_STORAGE_BUCKET", "product-images"),
            patch.object(store.requests, "post", side_effect=requests.Timeout),
            patch.object(upload, "save", side_effect=save_partial_file),
            patch.object(store.os, "remove", side_effect=PermissionError),
            self.assertLogs(store.app.logger, level="WARNING") as captured_logs,
        ):
            filename, status = store.save_uploaded_image(upload)

        self.assertIsNone(filename)
        self.assertEqual(status, "fallback_failed")
        saved_files = os.listdir(self.upload_directory)
        self.assertEqual(len(saved_files), 1)
        expected_path = os.path.join(self.upload_directory, saved_files[0])
        self.assertTrue(
            any(
                "Unable to remove incomplete local product image" in message
                and expected_path in message
                for message in captured_logs.output
            )
        )

    def test_timeout_upload_falls_back_locally(self):
        upload = FileStorage(
            stream=BytesIO(b"\x89PNG\r\n\x1a\n" + b"test-image-data"),
            filename="pickles.png",
            content_type="image/png",
        )
        with (
            patch.object(store, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(store, "SUPABASE_SERVICE_ROLE_KEY", "server-only-key"),
            patch.object(store, "SUPABASE_STORAGE_BUCKET", "product-images"),
            patch.object(store.requests, "post", side_effect=requests.Timeout),
        ):
            url, status = store.save_uploaded_image(upload)

        self.assertEqual(status, "fallback")
        self.assertRegex(url, r"^[0-9a-f]{32}\.png$")

    def test_network_error_upload_falls_back_locally(self):
        upload = FileStorage(
            stream=BytesIO(b"\x89PNG\r\n\x1a\n" + b"test-image-data"),
            filename="pickles.png",
            content_type="image/png",
        )
        with (
            patch.object(store, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(store, "SUPABASE_SERVICE_ROLE_KEY", "server-only-key"),
            patch.object(store, "SUPABASE_STORAGE_BUCKET", "product-images"),
            patch.object(store.requests, "post", side_effect=requests.ConnectionError),
        ):
            url, status = store.save_uploaded_image(upload)

        self.assertEqual(status, "fallback")
        self.assertRegex(url, r"^[0-9a-f]{32}\.png$")

    def test_invalid_supabase_configuration_is_not_uploaded(self):
        upload = FileStorage(
            stream=BytesIO(b"\x89PNG\r\n\x1a\n" + b"test-image-data"),
            filename="pickles.png",
            content_type="image/png",
        )
        configurations = (
            ("http://example.supabase.co", "server-only-key", "product-images"),
            ("https://example.supabase.co", "", "product-images"),
            ("https://example.supabase.co", "server-only-key", "bad bucket"),
        )
        for url, key, bucket in configurations:
            with (
                patch.object(store, "SUPABASE_URL", url),
                patch.object(store, "SUPABASE_SERVICE_ROLE_KEY", key),
                patch.object(store, "SUPABASE_STORAGE_BUCKET", bucket),
                patch.object(store.requests, "post") as post,
            ):
                local_url, status = store.save_uploaded_image(upload)
            post.assert_not_called()
            self.assertEqual(status, "fallback")
            self.assertRegex(local_url, r"^[0-9a-f]{32}\.png$")

    def test_absolute_and_relative_image_urls_are_resolved(self):
        absolute = "https://example.supabase.co/storage/v1/object/public/product-images/a.png"
        self.assertEqual(store.resolve_product_image_url(absolute), absolute)
        self.assertEqual(
            store.resolve_product_image_url("mango-pickle.png"),
            "/product-images/mango-pickle.png",
        )
        self.assertEqual(
            store.resolve_product_image_url(""),
            "/static/images/mango-pickle.png",
        )

    def test_missing_local_image_returns_404(self):
        response = self.client.get("/product-images/does-not-exist.png")
        self.assertEqual(response.status_code, 404)

    def _set_admin_flash_messages(self):
        with self.client.session_transaction() as browser_session:
            browser_session["admin_logged_in"] = True
            browser_session["_flashes"] = [
                ("warning", "Cloud image storage is unavailable."),
                ("error", "The image could not be stored completely."),
            ]

    def test_admin_products_displays_flashed_upload_messages(self):
        self._set_admin_flash_messages()

        response = self.client.get("/admin/products")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Cloud image storage is unavailable.", response.data)
        self.assertIn(b"The image could not be stored completely.", response.data)
        self.assertIn(b"flash-message-warning", response.data)
        self.assertIn(b"flash-message-error", response.data)

    def test_edit_product_displays_flashed_upload_messages(self):
        with store.app.app_context():
            product = store.Product(
                name=f"Flash Test Pickle {uuid4().hex}",
                price=10,
                unit="250g",
                image="mango-pickle.png",
                stock=1,
            )
            store.db.session.add(product)
            store.db.session.commit()
            self.product_id = product.id

        self._set_admin_flash_messages()

        response = self.client.get(f"/admin/products/edit/{self.product_id}")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Cloud image storage is unavailable.", response.data)
        self.assertIn(b"The image could not be stored completely.", response.data)
        self.assertIn(b"flash-message-warning", response.data)
        self.assertIn(b"flash-message-error", response.data)


if __name__ == "__main__":
    unittest.main()
