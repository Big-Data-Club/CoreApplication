"""Project discovery is bounded, owner-scoped and course-authorized."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from fastapi import HTTPException
from app.services.studio.studio_service import StudioService
from app.api.endpoints.studio import list_projects


class RecoveryTests(unittest.TestCase):
    def test_list_queries_only_owner_and_course(self):
        async def run():
            conn = AsyncMock()
            identifier = uuid4()
            conn.fetch.return_value = [{"id": identifier, "title": "Saved", "status": "generating"}]
            with patch("app.services.studio.studio_service.get_ai_conn") as pool:
                pool.return_value.__aenter__.return_value = conn
                result = await StudioService().list_projects(65, 10)
            query, *params = conn.fetch.call_args.args
            self.assertEqual(params, [65, 10])
            self.assertIn("course_id=$1 AND created_by=$2", query)
            self.assertIn("LIMIT 50", query)
            self.assertEqual(result[0]["id"], str(identifier))
        asyncio.run(run())

    def test_revoked_course_access_cannot_list_projects(self):
        async def run():
            with patch("app.api.endpoints.studio._verify"), patch("app.api.endpoints.studio.lms_sources", new=AsyncMock(side_effect=PermissionError("revoked"))), patch("app.api.endpoints.studio.studio_service.list_projects", new=AsyncMock()) as listing:
                with self.assertRaises(HTTPException) as error:
                    await list_projects(course_id=65, user_id=10, x_ai_secret="internal")
                self.assertEqual(error.exception.status_code, 403)
                listing.assert_not_awaited()
        asyncio.run(run())

    def test_missing_secret_rejected_before_listing(self):
        async def run():
            with patch("app.api.endpoints.studio.studio_service.list_projects", new=AsyncMock()) as listing:
                with self.assertRaises(HTTPException) as error:
                    await list_projects(course_id=65, user_id=10, x_ai_secret=None)
                self.assertEqual(error.exception.status_code, 401)
                listing.assert_not_awaited()
        asyncio.run(run())
