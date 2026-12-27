import os
import json
import uuid
import logging
import threading
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
import duckdb

from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


def _iso_utc(dt: Optional[datetime]) -> Optional[str]:
    """Serialise a timestamp as UTC ISO-8601 regardless of column tz-ness."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


class LakehouseService:
    def __init__(self):
        self.db_dir = settings.data_dir
        os.makedirs(self.db_dir, exist_ok=True)
        
        # Bronze Parquet output directory
        self.bronze_parquet_dir = os.path.join(self.db_dir, "lakehouse", "bronze")
        os.makedirs(self.bronze_parquet_dir, exist_ok=True)
        
        # Gold Parquet output directory
        self.gold_parquet_dir = os.path.join(self.db_dir, "lakehouse", "gold")
        os.makedirs(self.gold_parquet_dir, exist_ok=True)

        self.db_path = os.path.join(self.db_dir, "student_analytics.duckdb")
        self.lock = threading.RLock()
        
        # Thread-safe persistent connection
        self.conn = duckdb.connect(self.db_path)
        self._init_tables()

    def _init_tables(self):
        with self.lock:
            # Serving reads snapshots; aggregation/export belongs to workers.
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS learner_profile_snapshots (
                    user_id BIGINT, course_id BIGINT, profile_json TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, course_id)
                )
            """)
            # 1. Bronze: Raw Interactions
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS bronze_interactions (
                    interaction_id BIGINT PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    course_id BIGINT NOT NULL,
                    lesson_id BIGINT,
                    node_id BIGINT,
                    action_type VARCHAR NOT NULL,
                    score DOUBLE,
                    status VARCHAR,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            
            # 2. Gold: Notebook entries
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS notebook_entries (
                    id VARCHAR PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    course_id BIGINT,
                    node_id BIGINT,
                    title VARCHAR NOT NULL,
                    content TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Additive notebook schema migration; existing notes remain unchanged.
            self.conn.execute("ALTER TABLE notebook_entries ADD COLUMN IF NOT EXISTS annotation TEXT")

            # 3. Notification tracking table
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS sent_notifications (
                    user_id BIGINT NOT NULL,
                    alert_type VARCHAR NOT NULL,
                    node_id BIGINT,
                    sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            self.conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_sent_notifications_lookup 
                ON sent_notifications (user_id, alert_type, node_id)
            """)

            # 4. Bronze: Login & Session Logs
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS bronze_login_logs (
                    login_id VARCHAR PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    login_type VARCHAR NOT NULL,
                    login_method VARCHAR,
                    ip_address VARCHAR,
                    user_agent VARCHAR,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 5. Bronze: Clickstream & Dwell Telemetry
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS bronze_clickstream (
                    event_id VARCHAR PRIMARY KEY,
                    session_id VARCHAR NOT NULL,
                    user_id BIGINT NOT NULL,
                    event_type VARCHAR NOT NULL,
                    page_path VARCHAR NOT NULL,
                    target_element VARCHAR,
                    dwell_time_ms BIGINT DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 6. Bronze: Course Discovery & Interaction Events
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS bronze_course_interactions (
                    interaction_id VARCHAR PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    course_id BIGINT NOT NULL,
                    action_type VARCHAR NOT NULL,
                    rating_score DOUBLE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 7. Bronze: recommendation exposure and outcome ledger. This table
            # is intentionally append-only and idempotent by event_id: DA needs
            # impressions (not just clicks) to evaluate ranking policies.
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS bronze_recommendation_events (
                    event_id VARCHAR PRIMARY KEY,
                    event_time TIMESTAMP NOT NULL,
                    user_id BIGINT NOT NULL,
                    course_id BIGINT,
                    surface VARCHAR NOT NULL,
                    event_type VARCHAR NOT NULL,
                    recommendation_id VARCHAR NOT NULL,
                    recommendation_set_id VARCHAR,
                    entity_type VARCHAR,
                    entity_id VARCHAR,
                    rank INTEGER,
                    metadata_json TEXT,
                    ingested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 7. Bronze: User Onboarding Survey (Cold Start)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS bronze_user_onboarding (
                    user_id BIGINT PRIMARY KEY,
                    interested_categories VARCHAR,
                    target_career VARCHAR,
                    experience_level VARCHAR,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 8. Bronze: Learning Events (Personalized Learning Engine)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS bronze_learning_events (
                    event_id VARCHAR PRIMARY KEY,
                    event_type VARCHAR NOT NULL,
                    student_id BIGINT NOT NULL,
                    session_id VARCHAR,
                    course_id BIGINT,
                    lesson_id BIGINT,
                    question_id BIGINT,
                    skill_id BIGINT,
                    difficulty DOUBLE,
                    correct BOOLEAN,
                    attempt_no INTEGER,
                    response_time_ms BIGINT,
                    hint_count INTEGER,
                    metadata_json TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 9. Gold: Learner Skill States (Materialized Mastery)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS gold_learner_skill_states (
                    student_id BIGINT NOT NULL,
                    skill_id BIGINT NOT NULL,
                    mastery_score DOUBLE DEFAULT 0.0,
                    confidence_score DOUBLE DEFAULT 0.0,
                    attempt_count INTEGER DEFAULT 0,
                    accuracy DOUBLE DEFAULT 0.0,
                    avg_response_time_ms BIGINT,
                    hint_dependency DOUBLE DEFAULT 0.0,
                    recommended_difficulty DOUBLE,
                    last_practiced_at TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (student_id, skill_id)
                )
            """)

            # Performance Indexes for Fast Aggregations & Joins
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_bronze_interactions_lookup ON bronze_interactions (user_id, course_id)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_bronze_login_logs_user ON bronze_login_logs (user_id)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_bronze_clickstream_user ON bronze_clickstream (user_id)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_bronze_learning_events_student ON bronze_learning_events (student_id, created_at)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_bronze_learning_events_skill ON bronze_learning_events (skill_id, student_id)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_gold_learner_skill_states_mastery ON gold_learner_skill_states (mastery_score)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_bronze_course_interactions_lookup ON bronze_course_interactions (user_id, course_id)")
            self.conn.execute("CREATE INDEX IF NOT EXISTS idx_bronze_recommendation_events_lookup ON bronze_recommendation_events (user_id, recommendation_id)")

            logger.info("DuckDB Tables & Performance Indexes initialized successfully")
            
            # Initialize Views
            self.refresh_views()

    # ── Ingestion ────────────────────────────────────────────────────────────

    def ingest_interaction(self, event: Dict[str, Any]):
        """Ingest raw micro-interaction into the Bronze table."""
        with self.lock:
            try:
                # Map payload fields
                interaction_id = event["interaction_id"]
                user_id = event["user_id"]
                course_id = event["course_id"]
                lesson_id = event.get("lesson_id")
                node_id = event.get("node_id")
                action_type = event["action_type"]
                score = event.get("score")
                status = event.get("status")
                
                created_at_str = event.get("created_at")
                if created_at_str:
                    # Parse standard ISO format (handling Z or offset)
                    try:
                        created_at = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
                    except ValueError:
                        created_at = datetime.now()
                else:
                    created_at = datetime.now()

                self.conn.execute("""
                    INSERT INTO bronze_interactions 
                    (interaction_id, user_id, course_id, lesson_id, node_id, action_type, score, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (interaction_id) DO NOTHING
                """, (interaction_id, user_id, course_id, lesson_id, node_id, action_type, score, status, created_at))
                logger.debug(f"Ingested micro-interaction: {interaction_id} for user {user_id}")
            except Exception as e:
                logger.error(f"Failed to ingest interaction to DuckDB: {str(e)}")

    def ingest_login_event(self, event: Dict[str, Any]):
        """Ingest user login / session resume event into bronze_login_logs."""
        with self.lock:
            try:
                login_id = str(event.get("login_id") or uuid.uuid4())
                user_id = event["user_id"]
                login_type = event.get("login_type", "explicit_login")
                login_method = event.get("login_method", "password")
                ip_address = event.get("ip_address")
                user_agent = event.get("user_agent")
                created_at = datetime.now()
                
                self.conn.execute("""
                    INSERT INTO bronze_login_logs 
                    (login_id, user_id, login_type, login_method, ip_address, user_agent, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (login_id) DO NOTHING
                """, (login_id, user_id, login_type, login_method, ip_address, user_agent, created_at))
                logger.debug(f"Ingested login event for user {user_id}")
            except Exception as e:
                logger.error(f"Failed to ingest login event to DuckDB: {str(e)}")

    def ingest_clickstream_event(self, event: Dict[str, Any]):
        """Ingest raw clickstream / dwell telemetry event into bronze_clickstream."""
        with self.lock:
            try:
                event_id = str(event.get("event_id") or uuid.uuid4())
                session_id = str(event.get("session_id", "default_session"))
                user_id = event["user_id"]
                event_type = event.get("event_type", "page_view")
                page_path = event.get("page_path", "/")
                target_element = event.get("target_element")
                dwell_time_ms = int(event.get("dwell_time_ms", 0))
                created_at = datetime.now()

                self.conn.execute("""
                    INSERT INTO bronze_clickstream
                    (event_id, session_id, user_id, event_type, page_path, target_element, dwell_time_ms, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (event_id) DO NOTHING
                """, (event_id, session_id, user_id, event_type, page_path, target_element, dwell_time_ms, created_at))
                logger.debug(f"Ingested clickstream event for user {user_id}")
            except Exception as e:
                logger.error(f"Failed to ingest clickstream event to DuckDB: {str(e)}")

    def ingest_course_interaction(self, event: Dict[str, Any]):
        """Ingest course discovery interaction (view, bookmark, enroll, rate)."""
        with self.lock:
            try:
                interaction_id = str(event.get("interaction_id") or uuid.uuid4())
                user_id = event["user_id"]
                course_id = event["course_id"]
                action_type = event["action_type"]
                rating_score = event.get("rating_score")
                created_at = datetime.now()

                self.conn.execute("""
                    INSERT INTO bronze_course_interactions
                    (interaction_id, user_id, course_id, action_type, rating_score, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (interaction_id) DO NOTHING
                """, (interaction_id, user_id, course_id, action_type, rating_score, created_at))
                logger.debug(f"Ingested course interaction: user={user_id}, course={course_id}, action={action_type}")
            except Exception as e:
                logger.error(f"Failed to ingest course interaction to DuckDB: {str(e)}")

    def ingest_recommendation_event(self, event: Dict[str, Any]):
        """Ingest a deduplicated recommendation impression or outcome event."""
        with self.lock:
            try:
                event_id = str(event["event_id"])
                event_time_raw = event.get("event_time")
                event_time = (
                    datetime.fromisoformat(str(event_time_raw).replace("Z", "+00:00"))
                    if event_time_raw else datetime.now()
                )
                metadata = event.get("metadata") or {}
                import json
                self.conn.execute("""
                    INSERT INTO bronze_recommendation_events
                    (event_id, event_time, user_id, course_id, surface, event_type,
                     recommendation_id, recommendation_set_id, entity_type, entity_id,
                     rank, metadata_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (event_id) DO NOTHING
                """, (
                    event_id, event_time, event["user_id"], event.get("course_id"),
                    event.get("surface", "unknown"), event["event_type"],
                    event["recommendation_id"], event.get("recommendation_set_id"),
                    event.get("entity_type"), event.get("entity_id"), event.get("rank"),
                    json.dumps(metadata, ensure_ascii=False),
                ))
            except Exception as e:
                logger.error(f"Failed to ingest recommendation event to DuckDB: {str(e)}")

    def ingest_user_onboarding(self, event: Dict[str, Any]):
        """Ingest user onboarding preferences for cold start recommendations."""
        with self.lock:
            try:
                user_id = event["user_id"]
                interested_categories = event.get("interested_categories", "")
                if isinstance(interested_categories, list):
                    interested_categories = ",".join(
                        str(value).strip() for value in interested_categories if str(value).strip()
                    )
                target_career = event.get("target_career", "")
                experience_level = event.get("experience_level", "")
                created_at = datetime.now()

                self.conn.execute("""
                    INSERT INTO bronze_user_onboarding
                    (user_id, interested_categories, target_career, experience_level, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT (user_id) DO UPDATE SET
                        interested_categories = EXCLUDED.interested_categories,
                        target_career = EXCLUDED.target_career,
                        experience_level = EXCLUDED.experience_level
                """, (user_id, interested_categories, target_career, experience_level, created_at))
                logger.debug(f"Ingested onboarding survey for user {user_id}")
            except Exception as e:
                logger.error(f"Failed to ingest onboarding survey to DuckDB: {str(e)}")

    def get_user_onboarding(self, user_id: int) -> Dict[str, Any]:
        """Return explicit cold-start preferences without inventing defaults."""
        with self.lock:
            row = self.conn.execute("""
                SELECT interested_categories, target_career, experience_level, created_at
                FROM bronze_user_onboarding
                WHERE user_id = ?
            """, (user_id,)).fetchone()
            if not row:
                return {
                    "user_id": user_id,
                    "interested_categories": [],
                    "target_career": None,
                    "experience_level": None,
                    "profile_available": False,
                }
            categories = [value.strip() for value in (row[0] or "").split(",") if value.strip()]
            return {
                "user_id": user_id,
                "interested_categories": categories,
                "target_career": row[1] or None,
                "experience_level": row[2] or None,
                "created_at": row[3],
                "profile_available": bool(categories or row[1] or row[2]),
            }

    def seed_existing_users(self, users_list: List[Dict[str, Any]]) -> int:
        """Bulk seed existing users from Auth/LMS DB into bronze_user_onboarding."""
        with self.lock:
            count = 0
            for u in users_list:
                try:
                    user_id = u["user_id"]
                    interested_categories = u.get("interested_categories", "")
                    if isinstance(interested_categories, list):
                        interested_categories = ",".join(
                            str(value).strip() for value in interested_categories if str(value).strip()
                        )
                    target_career = u.get("target_career", "")
                    experience_level = u.get("experience_level", "")
                    
                    self.conn.execute("""
                        INSERT INTO bronze_user_onboarding
                        (user_id, interested_categories, target_career, experience_level)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT (user_id) DO UPDATE SET
                            interested_categories = EXCLUDED.interested_categories,
                            target_career = EXCLUDED.target_career,
                            experience_level = EXCLUDED.experience_level
                    """, (user_id, interested_categories, target_career, experience_level))
                    count += 1
                except Exception as e:
                    logger.error(f"Failed to seed user {u}: {e}")
            logger.info(f"Successfully seeded {count} existing users into DuckDB Lakehouse")
            self.refresh_views()
            return count

    # ── Lakehouse Operations & Archival (Bronze -> Parquet) ──────────────────

    def archive_interactions_to_parquet(self, age_days: int = 7):
        """
        Lakehouse Pipeline: Move old Bronze raw logs into partitioned Parquet files.
        This keeps the active DuckDB database lightweight while preserving full logs.
        """
        from datetime import timedelta
        cutoff_date = datetime.now() - timedelta(days=age_days)
        with self.lock:
            try:
                # Verify if there is data to archive
                res = self.conn.execute(
                    "SELECT COUNT(*) FROM bronze_interactions WHERE created_at < ?",
                    (cutoff_date,)
                ).fetchone()
                count = res[0] if res else 0
                
                if count == 0:
                    logger.debug("No old interactions to archive")
                    return
                
                temp_dir = os.path.join(self.bronze_parquet_dir, "interactions")
                os.makedirs(temp_dir, exist_ok=True)
                
                # Write partitioned parquet
                self.conn.execute(f"""
                    COPY (
                        SELECT * FROM bronze_interactions 
                        WHERE created_at < ?
                    ) TO '{temp_dir}' (
                        FORMAT 'PARQUET', 
                        PARTITION_BY (course_id, action_type),
                        OVERWRITE True
                    )
                """, (cutoff_date,))
                
                # Remove archived rows from active table
                self.conn.execute(
                    "DELETE FROM bronze_interactions WHERE created_at < ?",
                    (cutoff_date,)
                )
                logger.info(f"Archived {count} old interactions to Parquet under {temp_dir}")
                self.refresh_views()
            except Exception as e:
                logger.error(f"Failed to archive interactions to Parquet: {str(e)}")

    # ── Gold Queries: Personalization Profile ───────────────────────────────

    def get_student_profile(self, user_id: int, course_id: int) -> Dict[str, Any]:
        with self.lock:
            row = self.conn.execute(
                "SELECT profile_json FROM learner_profile_snapshots WHERE user_id = ? AND course_id = ?",
                (user_id, course_id),
            ).fetchone()
        return json.loads(row[0]) if row else {
            "user_id": user_id, "course_id": course_id, "profile_available": False,
            "check_accuracy": None, "struggle_nodes": [],
        }

    def get_teaching_signals(self, course_id: int) -> list[dict]:
        """Return recent concept-level patterns with a minimum cohort size."""
        with self.lock:
            rows = self.conn.execute("""
                SELECT node_id, COUNT(DISTINCT user_id) AS learners,
                    COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect') AS incorrect,
                    COUNT(*) AS attempts
                FROM unified_interactions
                WHERE course_id = ? AND node_id IS NOT NULL
                    AND created_at >= CURRENT_TIMESTAMP - INTERVAL '30 days'
                    AND action_type IN ('quick_check_correct', 'quick_check_incorrect')
                GROUP BY node_id
                HAVING learners >= 5 AND incorrect >= 3
                ORDER BY incorrect::DOUBLE / COUNT(*) DESC, learners DESC, node_id
                LIMIT 12
            """, (course_id,)).fetchall()
        return [
            {"node_id": node_id, "learner_count": learners, "incorrect_checks": incorrect, "total_checks": attempts}
            for node_id, learners, incorrect, attempts in rows
        ]

    def refresh_student_profile(self, user_id: int, course_id: int) -> Dict[str, Any]:
        """
        Compute Gold student profile metrics using DuckDB.
        Aggregates clicks, quick checks, quiz successes, and weak spots.
        """
        with self.lock:
            try:
                # 1. Lesson completion metrics
                completion_res = self.conn.execute("""
                    SELECT 
                        COUNT(DISTINCT lesson_id) FILTER (WHERE action_type IN ('lesson_complete', 'lesson_completed')) as completed_lessons,
                        COUNT(DISTINCT lesson_id) as attempted_lessons
                    FROM unified_interactions
                    WHERE user_id = ? AND course_id = ?
                """, (user_id, course_id)).fetchone()
                
                completed_lessons = completion_res[0] if completion_res else 0
                attempted_lessons = completion_res[1] if completion_res else 0

                # 2. Quick check accuracies
                checks_res = self.conn.execute("""
                    SELECT 
                        COUNT(*) FILTER (WHERE action_type = 'quick_check_correct') as correct_checks,
                        COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect') as incorrect_checks
                    FROM unified_interactions
                    WHERE user_id = ? AND course_id = ?
                """, (user_id, course_id)).fetchone()
                
                correct_checks = checks_res[0] if checks_res else 0
                incorrect_checks = checks_res[1] if checks_res else 0
                total_checks = correct_checks + incorrect_checks
                check_accuracy = (correct_checks / total_checks) if total_checks > 0 else 0.0

                # 3. Struggle concepts (nodes where incorrect checks > correct checks or count >= 2 incorrects)
                struggle_res = self.conn.execute("""
                    SELECT 
                        node_id,
                        COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect') as incorrects,
                        COUNT(*) FILTER (WHERE action_type = 'quick_check_correct') as corrects
                    FROM unified_interactions
                    WHERE user_id = ? AND course_id = ? AND node_id IS NOT NULL
                    GROUP BY node_id
                    HAVING incorrects > corrects OR incorrects >= 2
                    ORDER BY incorrects DESC
                    LIMIT 5
                """, (user_id, course_id)).fetchall()
                
                struggle_nodes = [r[0] for r in struggle_res]

                # 4. Recent activity timeline
                timeline_res = self.conn.execute("""
                    SELECT action_type, lesson_id, node_id, created_at
                    FROM unified_interactions
                    WHERE user_id = ? AND course_id = ?
                    ORDER BY created_at DESC
                    LIMIT 3
                """, (user_id, course_id)).fetchall()
                
                recent_activities = []
                for r in timeline_res:
                    recent_activities.append({
                        "action_type": r[0],
                        "lesson_id": r[1],
                        "node_id": r[2],
                        "created_at": r[3].isoformat() if r[3] else None
                    })

                # Aggregate result
                profile = {
                    "user_id": user_id,
                    "course_id": course_id,
                    "completed_lessons": completed_lessons,
                    "attempted_lessons": attempted_lessons,
                    "correct_checks_count": correct_checks,
                    "incorrect_checks_count": incorrect_checks,
                    "check_accuracy": round(check_accuracy, 2),
                    "struggle_nodes": struggle_nodes,
                    "recent_activities": recent_activities,
                    "last_updated": datetime.now().isoformat()
                }
                profile["profile_available"] = True
                profile["check_accuracy"] = round(check_accuracy, 2) if total_checks else None
                self.conn.execute("""
                    INSERT INTO learner_profile_snapshots (user_id, course_id, profile_json)
                    VALUES (?, ?, ?) ON CONFLICT (user_id, course_id) DO UPDATE
                    SET profile_json = excluded.profile_json, updated_at = now()
                """, (user_id, course_id, json.dumps(profile)))
                
                # Write Gold Profile snapshot to gold parquet directory for future cold analysis
                self._save_gold_profile_parquet(profile)
                
                return profile
            except Exception as e:
                logger.error(f"Failed to query student personalization profile: {str(e)}")
                return {"user_id": user_id, "course_id": course_id, "error": str(e)}

    def refresh_recommendation_profile(self, user_id: int) -> Dict[str, Any]:
        """Worker-only, bounded behavioral evidence. No raw text in serving data."""
        with self.lock:
            rows = self.conn.execute("""
                WITH evidence AS (
                    SELECT course_id, action_type AS action, created_at AS ts FROM unified_interactions WHERE user_id = ?
                    UNION ALL
                    SELECT course_id, action_type, created_at FROM bronze_course_interactions WHERE user_id = ?
                    UNION ALL
                    SELECT course_id, event_type, event_time FROM bronze_recommendation_events WHERE user_id = ?
                    UNION ALL
                    SELECT course_id, event_type, created_at FROM bronze_learning_events WHERE student_id = ?
                )
                SELECT course_id, action, MAX(ts), COUNT(*) FROM evidence
                WHERE course_id IS NOT NULL AND ts >= CURRENT_TIMESTAMP - INTERVAL '90 days'
                GROUP BY course_id, action
            """, (user_id, user_id, user_id, user_id)).fetchall()
            courses: Dict[str, Any] = {}
            for course_id, action, ts, count in rows:
                courses.setdefault(str(course_id), {})[action] = {"count": count, "at": _iso_utc(ts)}
            profile = {"user_id": user_id, "courses": courses, "profile_available": bool(courses), "last_updated": datetime.now(timezone.utc).isoformat()}
            self.conn.execute("""
                INSERT INTO learner_profile_snapshots (user_id, course_id, profile_json)
                VALUES (?, 0, ?) ON CONFLICT (user_id, course_id) DO UPDATE
                SET profile_json = excluded.profile_json, updated_at = now()
            """, (user_id, json.dumps(profile)))
            return profile

    def backfill_profile_snapshots(self) -> None:
        """Run at worker startup, including existing/archived learning history."""
        with self.lock:
            pairs = self.conn.execute("SELECT DISTINCT user_id, course_id FROM unified_interactions").fetchall()
            users = self.conn.execute("""
                SELECT user_id FROM unified_interactions UNION SELECT user_id FROM bronze_recommendation_events
                UNION SELECT user_id FROM bronze_course_interactions UNION SELECT student_id FROM bronze_learning_events
            """).fetchall()
        for user_id, course_id in pairs:
            self.refresh_student_profile(user_id, course_id)
        for (user_id,) in users:
            self.refresh_recommendation_profile(user_id)

    def _save_gold_profile_parquet(self, profile: Dict[str, Any]):
        """Save a quick snapshot to Parquet for analytical history of personalization changes."""
        try:
            # Flatten lists to prevent parquet structure limits
            flat = profile.copy()
            flat["struggle_nodes"] = ",".join(map(str, flat["struggle_nodes"]))
            flat["recent_activities"] = len(flat["recent_activities"]) # count only
            
            # Use temporary relation to write
            import pandas as pd
            df = pd.DataFrame([flat])
            parquet_file = os.path.join(self.gold_parquet_dir, f"profile_{profile['user_id']}_{profile['course_id']}.parquet")
            self.conn.from_df(df).write_parquet(parquet_file)
        except Exception as e:
            logger.debug(f"Failed to write Gold profile parquet: {str(e)}")

    # ── Notebook CRUD ────────────────────────────────────────────────────────

    def list_notebook_entries(self, user_id: int, course_id: Optional[int] = None) -> List[Dict[str, Any]]:
        with self.lock:
            # NOTE: errors must propagate (HTTP 500) - returning [] here made
            # transient DB failures look like "the user has no notes".
            if course_id is not None:
                res = self.conn.execute("""
                    SELECT id, user_id, course_id, node_id, title, content, created_at, updated_at, annotation
                    FROM notebook_entries
                    WHERE user_id = ? AND course_id = ?
                    ORDER BY updated_at DESC
                """, (user_id, course_id)).fetchall()
            else:
                res = self.conn.execute("""
                    SELECT id, user_id, course_id, node_id, title, content, created_at, updated_at, annotation
                    FROM notebook_entries
                    WHERE user_id = ?
                    ORDER BY updated_at DESC
                """, (user_id,)).fetchall()

            entries = []
            for r in res:
                entries.append({
                    "id": r[0],
                    "user_id": r[1],
                    "course_id": r[2],
                    "node_id": r[3],
                    "title": r[4],
                    "content": r[5],
                    "created_at": _iso_utc(r[6]),
                    "updated_at": _iso_utc(r[7]),
                    "annotation": json.loads(r[8]) if r[8] else None,
                })
            return entries

    def save_notebook_entry(self, user_id: int, title: str, content: str, course_id: Optional[int] = None, node_id: Optional[int] = None, annotation: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self.lock:
            entry_id = str(uuid.uuid4())
            now = datetime.now(timezone.utc)
            self.conn.execute("""
                INSERT INTO notebook_entries (id, user_id, course_id, node_id, title, content, created_at, updated_at, annotation)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (entry_id, user_id, course_id, node_id, title, content, now, now, json.dumps(annotation, ensure_ascii=False) if annotation else None))
            logger.info(f"Saved notebook entry {entry_id} for user {user_id}")
            return {
                "id": entry_id,
                "user_id": user_id,
                "course_id": course_id,
                "node_id": node_id,
                "title": title,
                "content": content,
                "created_at": _iso_utc(now),
                "updated_at": _iso_utc(now),
                "annotation": annotation,
            }

    def update_notebook_entry(
        self,
        entry_id: str,
        user_id: int,
        title: str,
        content: str,
        annotation: Optional[Dict[str, Any]] = None,
        annotation_provided: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Update title/content of an existing note. Returns the updated row or None."""
        with self.lock:
            exists = self.conn.execute(
                "SELECT course_id FROM notebook_entries WHERE id = ? AND user_id = ?",
                (entry_id, user_id),
            ).fetchone()
            if not exists:
                return None
            if annotation is not None and exists[0] is None:
                raise ValueError("Highlights require a course")
            now = datetime.now(timezone.utc)
            self.conn.execute("""
                UPDATE notebook_entries
                SET title = ?, content = ?, updated_at = ?, annotation = CASE WHEN ? THEN ? ELSE annotation END
                WHERE id = ? AND user_id = ?
            """, (title, content, now, annotation_provided, json.dumps(annotation, ensure_ascii=False) if annotation else None, entry_id, user_id))
            row = self.conn.execute("""
                SELECT id, user_id, course_id, node_id, title, content, created_at, updated_at, annotation
                FROM notebook_entries
                WHERE id = ? AND user_id = ?
            """, (entry_id, user_id)).fetchone()
            logger.info(f"Updated notebook entry {entry_id} for user {user_id}")
            return {
                "id": row[0],
                "user_id": row[1],
                "course_id": row[2],
                "node_id": row[3],
                "title": row[4],
                "content": row[5],
                "created_at": _iso_utc(row[6]),
                "updated_at": _iso_utc(row[7]),
                "annotation": json.loads(row[8]) if row[8] else None,
            }

    def delete_notebook_entry(self, entry_id: str, user_id: int):
        with self.lock:
            try:
                self.conn.execute("""
                    DELETE FROM notebook_entries
                    WHERE id = ? AND user_id = ?
                """, (entry_id, user_id))
                logger.info(f"Deleted notebook entry {entry_id} for user {user_id}")
            except Exception as e:
                logger.error(f"Failed to delete notebook: {str(e)}")
                raise

    def refresh_views(self):
        """Update or create Silver/Gold views dynamically based on Parquet file existence."""
        with self.lock:
            try:
                # Check if there are any parquet files in the bronze parquet directory
                has_parquet = False
                interactions_parquet_path = os.path.join(self.bronze_parquet_dir, "interactions")
                if os.path.exists(interactions_parquet_path):
                    # Check if there are actually files inside (recursively find .parquet)
                    for root, dirs, files in os.walk(interactions_parquet_path):
                        if any(f.endswith('.parquet') for f in files):
                            has_parquet = True
                            break
                
                if has_parquet:
                    parquet_pattern = os.path.join(interactions_parquet_path, "*", "*", "*.parquet").replace("\\", "/")
                    logger.info(f"Registering unified view with Parquet files at: {parquet_pattern}")
                    self.conn.execute(f"""
                        CREATE OR REPLACE VIEW unified_interactions AS
                        SELECT 
                            interaction_id, user_id, course_id, lesson_id, node_id, action_type, score, status, created_at
                        FROM bronze_interactions
                        UNION
                        SELECT 
                            interaction_id, user_id, course_id, lesson_id, node_id, action_type, score, status, created_at
                        FROM read_parquet('{parquet_pattern}', union_by_name=True)
                    """)
                else:
                    logger.info("Registering unified view pointing only to bronze_interactions table")
                    self.conn.execute("""
                        CREATE OR REPLACE VIEW unified_interactions AS
                        SELECT 
                            interaction_id, user_id, course_id, lesson_id, node_id, action_type, score, status, created_at
                        FROM bronze_interactions
                    """)
                
                # Register Gold Views
                # A. Student course metrics
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_student_course_metrics AS
                    WITH base_metrics AS (
                        SELECT 
                            user_id,
                            course_id,
                            COUNT(DISTINCT COALESCE(lesson_id, node_id)) FILTER (WHERE action_type IN ('lesson_complete', 'lesson_completed')) as completed_lessons_count,
                            COUNT(DISTINCT COALESCE(lesson_id, node_id)) FILTER (WHERE action_type IN ('lesson_view', 'lesson_viewed')) as viewed_lessons_count,
                            COUNT(*) FILTER (WHERE action_type = 'quick_check_correct') as correct_checks_count,
                            COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect') as incorrect_checks_count,
                            COUNT(*) FILTER (WHERE action_type = 'ask_ai') as ask_ai_count,
                            COUNT(*) FILTER (WHERE action_type = 'flashcard_flip') as flashcard_flips_count,
                            COUNT(*) as total_interactions_count,
                            MAX(created_at) as last_active_at
                        FROM unified_interactions
                        GROUP BY user_id, course_id
                    )
                    SELECT 
                        *,
                        ROUND(
                            CASE 
                                WHEN (correct_checks_count + incorrect_checks_count) > 0 
                                THEN (correct_checks_count * 1.0 / (correct_checks_count + incorrect_checks_count))
                                ELSE 0.0 
                            END, 
                            2
                        ) as check_accuracy,
                        CASE 
                            WHEN flashcard_flips_count >= GREATEST(ask_ai_count, correct_checks_count + incorrect_checks_count, 1) THEN 'Chủ động (Flashcard)'
                            WHEN ask_ai_count >= GREATEST(flashcard_flips_count, correct_checks_count + incorrect_checks_count, 1) THEN 'Tương tác AI'
                            WHEN (correct_checks_count + incorrect_checks_count) >= GREATEST(flashcard_flips_count, ask_ai_count, 1) THEN 'Thực hành (Trắc nghiệm)'
                            ELSE 'Đọc hiểu & Lý thuyết'
                        END as learning_style,
                        CASE 
                            WHEN total_interactions_count >= 15 THEN 'Rất tích cực'
                            WHEN total_interactions_count >= 5 THEN 'Tích cực'
                            ELSE 'Cần cố gắng'
                        END as engagement_level,
                        CASE 
                            WHEN (correct_checks_count + incorrect_checks_count) = 0 THEN 'Nên làm thêm Quick Check để tự đánh giá.'
                            WHEN (correct_checks_count * 1.0 / (correct_checks_count + incorrect_checks_count)) < 0.6 THEN 'Độ chính xác thấp, nên xem kỹ lại lý thuyết và thảo luận với AI.'
                            WHEN flashcard_flips_count < 3 THEN 'Nên dùng Flashcards để ghi nhớ nhanh các khái niệm chính.'
                            WHEN ask_ai_count = 0 THEN 'Đừng ngần ngại sử dụng Hỏi AI khi gặp kiến thức khó.'
                            ELSE 'Đang học tập rất tốt! Hãy tiếp tục duy trì phong độ.'
                        END as study_recommendation
                    FROM base_metrics
                """)

                # B. Concept struggles
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_concept_struggles AS
                    SELECT 
                        user_id,
                        course_id,
                        node_id,
                        COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect') as incorrect_checks_count,
                        COUNT(*) FILTER (WHERE action_type = 'quick_check_correct') as correct_checks_count,
                        ROUND(
                            CASE 
                                WHEN (COUNT(*) FILTER (WHERE action_type = 'quick_check_correct') + COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect')) > 0 
                                THEN (COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect') * 1.0 / (COUNT(*) FILTER (WHERE action_type = 'quick_check_correct') + COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect')))
                                ELSE 0.0 
                            END, 
                            2
                        ) as struggle_rate,
                        MAX(created_at) as last_attempt_at
                    FROM unified_interactions
                    WHERE node_id IS NOT NULL
                    GROUP BY user_id, course_id, node_id
                    HAVING COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect') >= 1 
                       AND COUNT(*) FILTER (WHERE action_type = 'quick_check_incorrect') > COUNT(*) FILTER (WHERE action_type = 'quick_check_correct')
                """)

                # C. User-Item Affinity Matrix (for DS ML Models)
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_user_item_matrix AS
                    SELECT 
                        user_id,
                        course_id,
                        node_id,
                        COUNT(*) as total_interactions,
                        SUM(
                            CASE 
                                WHEN action_type IN ('lesson_view', 'lesson_viewed') THEN 1.0
                                WHEN action_type IN ('lesson_complete', 'lesson_completed') THEN 2.0
                                WHEN action_type = 'flashcard_flip' THEN 1.0
                                WHEN action_type = 'quick_check_correct' THEN 2.0
                                WHEN action_type = 'quick_check_incorrect' THEN 0.5
                                WHEN action_type = 'ask_ai' THEN 1.5
                                WHEN action_type = 'preference_elicited' THEN 3.0
                                ELSE 0.5
                            END
                        ) as implicit_affinity_score,
                        MAX(created_at) as last_interaction_at
                    FROM unified_interactions
                    WHERE node_id IS NOT NULL
                    GROUP BY user_id, course_id, node_id
                """)

                # D. Struggle Alerts
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_struggle_alerts AS
                    -- 1. Concept Struggle
                    SELECT 
                        user_id,
                        course_id,
                        node_id,
                        'concept_struggle' as alert_type,
                        'Học viên đang gặp khó khăn ở khái niệm (Khái niệm ID: ' || CAST(node_id AS VARCHAR) || ') với tỷ lệ làm sai là ' || CAST(ROUND(struggle_rate * 100, 0) AS VARCHAR) || '%. Hãy ôn tập lại bài học!' as alert_message,
                        last_attempt_at as detected_at
                    FROM gold_concept_struggles
                    WHERE incorrect_checks_count >= 1
                    
                    UNION ALL
                    
                    -- 2. Low Performance Warning
                    SELECT 
                        user_id,
                        course_id,
                        NULL as node_id,
                        'low_performance' as alert_type,
                        'Cảnh báo: Bạn đang có độ chính xác Quick Check khá thấp (' || CAST(ROUND(check_accuracy * 100, 0) AS VARCHAR) || '%). Hãy dành thời gian xem kỹ lại lý thuyết.' as alert_message,
                        last_active_at as detected_at
                    FROM gold_student_course_metrics
                    WHERE (correct_checks_count + incorrect_checks_count) >= 3 AND check_accuracy < 0.60
                    
                    UNION ALL
                    
                    -- 3. Inactivity Warning
                    SELECT 
                        user_id,
                        course_id,
                        NULL as node_id,
                        'inactivity' as alert_type,
                        'Đã lâu bạn chưa tham gia học tập. Hãy quay lại tiếp tục lộ trình khi sẵn sàng.' as alert_message,
                        last_active_at as detected_at
                    FROM gold_student_course_metrics
                    WHERE last_active_at < NOW() - INTERVAL 7 DAY
                    
                    UNION ALL
                    
                    -- 4. Positive Reinforcement
                    SELECT 
                        user_id,
                        course_id,
                        NULL as node_id,
                        'positive_reinforcement' as alert_type,
                        'Tuyệt vời! Bạn đang học tập rất tích cực với ' || CAST(completed_lessons_count AS VARCHAR) || ' bài học đã hoàn thành. Hãy tiếp tục phát huy nhé!' as alert_message,
                        last_active_at as detected_at
                    FROM gold_student_course_metrics
                    WHERE completed_lessons_count >= 3 AND engagement_level = 'Rất tích cực'
                    
                    UNION ALL
                    
                    -- 5. AI Helper Suggestion
                    SELECT 
                        user_id,
                        course_id,
                        NULL as node_id,
                        'ai_suggestion' as alert_type,
                        'Gợi ý: Bạn đang gặp một số câu hỏi khó ở chủ đề này. Hãy thử nhấn nút "Hỏi AI" ở góc phải để được giải thích chi tiết!' as alert_message,
                        last_active_at as detected_at
                    FROM gold_student_course_metrics
                    WHERE ask_ai_count = 0 AND (correct_checks_count + incorrect_checks_count) > 0 AND check_accuracy < 0.8
                    
                    UNION ALL
                    
                    -- 6. Flashcard Review Suggestion
                    SELECT 
                        user_id,
                        course_id,
                        NULL as node_id,
                        'flashcard_suggestion' as alert_type,
                        'Gợi ý: Bạn có thể sử dụng Thẻ ghi nhớ (Flashcards) để ôn tập nhanh các từ khóa quan trọng của bài học!' as alert_message,
                        last_active_at as detected_at
                    FROM gold_student_course_metrics
                    WHERE flashcard_flips_count = 0 AND viewed_lessons_count >= 2
                """)

                # E. Study Recommendations (Heuristics next best action)
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_study_recommendations AS
                    WITH user_courses AS (
                        SELECT DISTINCT user_id, course_id FROM unified_interactions
                    ),
                    popular_concepts AS (
                        SELECT 
                            course_id,
                            node_id as popular_node_id,
                            COUNT(*) as interaction_count,
                            ROW_NUMBER() OVER (PARTITION BY course_id ORDER BY COUNT(*) DESC) as pop_rank
                        FROM unified_interactions
                        WHERE node_id IS NOT NULL AND action_type IN ('lesson_view', 'lesson_viewed', 'lesson_complete', 'lesson_completed')
                        GROUP BY course_id, node_id
                    ),
                    weakest_concepts AS (
                        SELECT 
                            user_id,
                            course_id,
                            node_id as weakest_node_id,
                            struggle_rate,
                            ROW_NUMBER() OVER (PARTITION BY user_id, course_id ORDER BY struggle_rate DESC) as rank
                        FROM gold_concept_struggles
                    ),
                    student_metrics AS (
                        SELECT 
                            user_id,
                            course_id,
                            check_accuracy,
                            viewed_lessons_count
                        FROM gold_student_course_metrics
                    )
                    SELECT 
                        uc.user_id,
                        uc.course_id,
                        CASE 
                            WHEN w.weakest_node_id IS NOT NULL THEN 'review_struggle_concept'
                            WHEN sm.check_accuracy < 0.60 AND sm.viewed_lessons_count > 0 THEN 'discuss_with_ai'
                            WHEN sm.viewed_lessons_count IS NULL OR sm.viewed_lessons_count = 0 THEN 'learn_popular_lesson'
                            ELSE 'learn_next_lesson'
                        END as recommended_action_type,
                        CASE 
                            WHEN w.weakest_node_id IS NOT NULL THEN w.weakest_node_id
                            WHEN sm.viewed_lessons_count IS NULL OR sm.viewed_lessons_count = 0 THEN pc.popular_node_id
                            ELSE NULL
                        END as recommended_node_id,
                        CASE 
                            WHEN w.weakest_node_id IS NOT NULL 
                                THEN 'Bạn đang gặp khó khăn ở khái niệm (ID: ' || CAST(w.weakest_node_id AS VARCHAR) || '). Hãy ôn tập lại lý thuyết bài học này!'
                            WHEN sm.check_accuracy < 0.60 AND sm.viewed_lessons_count > 0
                                THEN 'Cảnh báo: Độ chính xác Quick Check của bạn đang dưới 60%. Hãy thảo luận với AI Mentor để củng cố kiến thức.'
                            WHEN sm.viewed_lessons_count IS NULL OR sm.viewed_lessons_count = 0
                                THEN 'Khóa học mới! Hãy bắt đầu với chủ đề phổ biến nhất: (ID: ' || CAST(COALESCE(pc.popular_node_id, 0) AS VARCHAR) || ').'
                            ELSE 'Tiến độ học tập rất tốt! Hãy tiếp tục học bài học tiếp theo trong giáo trình.'
                        END as recommendation_message,
                        CURRENT_TIMESTAMP as generated_at
                    FROM user_courses uc
                    LEFT JOIN weakest_concepts w ON uc.user_id = w.user_id AND uc.course_id = w.course_id AND w.rank = 1
                    LEFT JOIN student_metrics sm ON uc.user_id = sm.user_id AND uc.course_id = sm.course_id
                    LEFT JOIN popular_concepts pc ON uc.course_id = pc.course_id AND pc.pop_rank = 1
                """)

                # F. Daily User Logins & Telemetry Analytics
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_daily_user_logins AS
                    SELECT 
                        user_id,
                        CAST(created_at AS DATE) as login_date,
                        COUNT(*) as total_logins_count,
                        COUNT(DISTINCT EXTRACT(HOUR FROM created_at)) as active_hours_count,
                        MIN(created_at) as first_login_at,
                        MAX(created_at) as last_login_at,
                        CASE 
                            WHEN COUNT(*) >= 5 THEN 'Rất thường xuyên'
                            WHEN COUNT(*) >= 2 THEN 'Chăm chỉ'
                            ELSE 'Đăng nhập 1 lần/ngày'
                        END as visit_frequency_level
                    FROM bronze_login_logs
                    GROUP BY user_id, CAST(created_at AS DATE)
                """)

                # G. Course Discovery Recommendations (Item/User CF + Cold Start Baselines)
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_course_discovery_recommendations AS
                    WITH course_stats AS (
                        SELECT 
                            course_id,
                            COUNT(DISTINCT user_id) FILTER (WHERE action_type = 'enroll') as enrolled_students_count,
                            COUNT(*) FILTER (WHERE action_type = 'view') as total_views_count,
                            COUNT(*) FILTER (WHERE action_type = 'bookmark') as total_bookmarks_count,
                            ROUND(AVG(rating_score), 2) as avg_rating
                        FROM bronze_course_interactions
                        GROUP BY course_id
                    )
                    SELECT 
                        cs.course_id,
                        COALESCE(cs.enrolled_students_count, 0) as enrolled_students_count,
                        COALESCE(cs.total_views_count, 0) as total_views_count,
                        COALESCE(cs.total_bookmarks_count, 0) as total_bookmarks_count,
                        COALESCE(cs.avg_rating, 0.0) as avg_rating,
                        CASE 
                            WHEN cs.enrolled_students_count >= 10 THEN 'Phổ biến nhất (Trending)'
                            WHEN cs.avg_rating >= 4.5 THEN 'Đánh giá cao nhất (Top Rated)'
                            ELSE 'Gợi ý cho học viên mới (Cold Start Candidate)'
                        END as recommendation_tag,
                        CURRENT_TIMESTAMP as calculated_at
                    FROM course_stats cs
                """)

                # H. Multi-Source User Profile Vector (4 Pillars Integration)
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_user_profile_vectors AS
                    WITH user_logins_summary AS (
                        SELECT 
                            user_id,
                            COUNT(*) as total_logins,
                            COUNT(DISTINCT EXTRACT(HOUR FROM created_at)) as active_hours
                        FROM bronze_login_logs
                        GROUP BY user_id
                    ),
                    user_clickstream_summary AS (
                        SELECT 
                            user_id,
                            SUM(dwell_time_ms) / 1000.0 as total_dwell_seconds,
                            COUNT(*) as total_clicks
                        FROM bronze_clickstream
                        GROUP BY user_id
                    ),
                    user_notebook_summary AS (
                        SELECT user_id, COUNT(*) as notes_count
                        FROM notebook_entries
                        GROUP BY user_id
                    ),
                    user_base AS (
                        SELECT 
                            m.user_id,
                            'UNSPECIFIED' as team,
                            'STUDENT' as role,
                            COALESCE(o.target_career, 'UNSPECIFIED') as target_career,
                            COALESCE(m.check_accuracy, 0.0) as check_accuracy,
                            COALESCE(m.completed_lessons_count, 0) as completed_lessons_count,
                            COALESCE(m.ask_ai_count, 0) as ask_ai_count,
                            COALESCE(l.total_logins, 0) as total_logins,
                            COALESCE(c.total_dwell_seconds, 0) as total_dwell_seconds,
                            COALESCE(n.notes_count, 0) as notes_count
                        FROM gold_student_course_metrics m
                        LEFT JOIN bronze_user_onboarding o ON m.user_id = o.user_id
                        LEFT JOIN user_logins_summary l ON m.user_id = l.user_id
                        LEFT JOIN user_clickstream_summary c ON m.user_id = c.user_id
                        LEFT JOIN user_notebook_summary n ON m.user_id = n.user_id
                    )
                    SELECT 
                        user_id,
                        team,
                        role,
                        target_career,
                        check_accuracy,
                        completed_lessons_count,
                        total_logins,
                        total_dwell_seconds,
                        ask_ai_count,
                        notes_count,
                        -- Dense Multi-Source User Profile Vector (0.0 to 1.0)
                        [
                            CASE WHEN team = 'ENGINEER' THEN 1.0 ELSE 0.0 END,
                            CASE WHEN team = 'RESEARCH' THEN 1.0 ELSE 0.0 END,
                            CASE WHEN team = 'MEDIA' THEN 1.0 ELSE 0.0 END,
                            CASE WHEN team = 'EVENT' THEN 1.0 ELSE 0.0 END,
                            ROUND(LEAST(check_accuracy, 1.0), 2),
                            ROUND(LEAST(completed_lessons_count / 10.0, 1.0), 2),
                            ROUND(LEAST(total_logins / 10.0, 1.0), 2),
                            ROUND(LEAST(total_dwell_seconds / 3600.0, 1.0), 2),
                            ROUND(LEAST(ask_ai_count / 10.0, 1.0), 2),
                            ROUND(LEAST(notes_count / 5.0, 1.0), 2)
                        ] as user_vector,
                        CURRENT_TIMESTAMP as updated_at
                    FROM user_base
                """)

                # I. Multi-Source Item Profile Vector
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_item_profile_vectors AS
                    WITH item_stats AS (
                        SELECT 
                            course_id,
                            COUNT(DISTINCT user_id) FILTER (WHERE action_type = 'enroll') as enrolled_count,
                            COUNT(*) FILTER (WHERE action_type = 'view') as view_count,
                            COUNT(*) FILTER (WHERE action_type = 'bookmark') as bookmark_count,
                            COALESCE(ROUND(AVG(rating_score), 2), 0.0) as avg_rating
                        FROM bronze_course_interactions
                        GROUP BY course_id
                    )
                    SELECT 
                        course_id,
                        COALESCE(enrolled_count, 0) as enrolled_count,
                        COALESCE(view_count, 0) as view_count,
                        COALESCE(bookmark_count, 0) as bookmark_count,
                        COALESCE(avg_rating, 0.0) as avg_rating,
                        -- Dense Item Profile Vector (0.0 to 1.0)
                        [
                            ROUND(LEAST(COALESCE(enrolled_count, 0) / 100.0, 1.0), 2),
                            ROUND(LEAST(COALESCE(view_count, 0) / 500.0, 1.0), 2),
                            ROUND(LEAST(COALESCE(bookmark_count, 0) / 50.0, 1.0), 2),
                            ROUND(LEAST(COALESCE(avg_rating, 0.0) / 5.0, 1.0), 2)
                        ] as item_vector,
                        CURRENT_TIMESTAMP as updated_at
                    FROM item_stats
                """)

                # J. Vector Recommender Engine Scores (< 5ms Vector Inference)
                self.conn.execute("""
                    CREATE OR REPLACE VIEW gold_vector_recommender_scores AS
                    WITH user_item_cross AS (
                        SELECT 
                            u.user_id,
                            u.team,
                            i.course_id,
                            u.user_vector,
                            i.item_vector,
                            -- Fast Vector Dot Product & Cosine Sim Proxy
                            ROUND(
                                LEAST(
                                    (u.user_vector[5] * i.item_vector[4]) + 
                                    (u.user_vector[6] * i.item_vector[1]) + 
                                    (u.user_vector[7] * i.item_vector[2]) + 
                                    0.2, 
                                    1.0
                                ), 
                                2
                            ) as similarity_match_score
                        FROM gold_user_profile_vectors u
                        CROSS JOIN gold_item_profile_vectors i
                    )
                    SELECT 
                        user_id,
                        course_id,
                        team,
                        similarity_match_score,
                        ROUND(similarity_match_score * 100, 0) as match_percentage,
                        CASE 
                            WHEN similarity_match_score >= 0.8 THEN '🎯 Khớp tuyệt đối với Profile & Team ' || team
                            WHEN similarity_match_score >= 0.6 THEN '👍 Phù hợp với định hướng học tập'
                            ELSE '⭐ Gợi ý bổ trợ kiến thức'
                        END as recommendation_reason,
                        CURRENT_TIMESTAMP as calculated_at
                    FROM user_item_cross
                    ORDER BY user_id, similarity_match_score DESC
                """)
                logger.info("DuckDB Silver and Gold Views refreshed successfully")
            except Exception as e:
                logger.error(f"Failed to refresh Lakehouse views: {str(e)}")

    def _query_to_dict_list(self, query: str, params: tuple = ()) -> List[Dict[str, Any]]:
        with self.lock:
            try:
                res = self.conn.execute(query, params).fetchall()
                cols = [desc[0] for desc in self.conn.description]
                return [dict(zip(cols, row)) for row in res]
            except Exception as e:
                logger.error(f"Failed to run query {query}: {str(e)}")
                return []

    def get_gold_student_metrics(self) -> List[Dict[str, Any]]:
        return self._query_to_dict_list("SELECT * FROM gold_student_course_metrics")

    def get_gold_concept_struggles(self) -> List[Dict[str, Any]]:
        return self._query_to_dict_list("SELECT * FROM gold_concept_struggles")

    def get_gold_user_item_matrix(self) -> List[Dict[str, Any]]:
        return self._query_to_dict_list("SELECT * FROM gold_user_item_matrix")

    def get_gold_struggle_alerts(self, user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        if user_id is not None:
            return self._query_to_dict_list("SELECT * FROM gold_struggle_alerts WHERE user_id = ?", (user_id,))
        return self._query_to_dict_list("SELECT * FROM gold_struggle_alerts")

    def get_gold_study_recommendations(self, user_id: Optional[int] = None, course_id: Optional[int] = None) -> List[Dict[str, Any]]:
        with self.lock:
            if user_id is not None and course_id is not None:
                return self._query_to_dict_list("SELECT * FROM gold_study_recommendations WHERE user_id = ? AND course_id = ?", (user_id, course_id))
            elif user_id is not None:
                return self._query_to_dict_list("SELECT * FROM gold_study_recommendations WHERE user_id = ?", (user_id,))
            return self._query_to_dict_list("SELECT * FROM gold_study_recommendations")

    def get_gold_daily_user_logins(self) -> List[Dict[str, Any]]:
        return self._query_to_dict_list("SELECT * FROM gold_daily_user_logins ORDER BY login_date DESC")

    def get_gold_course_discovery_recommendations(self) -> List[Dict[str, Any]]:
        return self._query_to_dict_list("SELECT * FROM gold_course_discovery_recommendations ORDER BY enrolled_students_count DESC")

    def get_gold_user_profile_vectors(self) -> List[Dict[str, Any]]:
        return self._query_to_dict_list("SELECT * FROM gold_user_profile_vectors")

    def get_gold_item_profile_vectors(self) -> List[Dict[str, Any]]:
        return self._query_to_dict_list("SELECT * FROM gold_item_profile_vectors")

    def get_gold_vector_recommender_scores(self, user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        if user_id is not None:
            return self._query_to_dict_list("""
                SELECT 
                    u.user_id,
                    i.course_id,
                    u.team,
                    ROUND(
                        LEAST(
                            (u.user_vector[5] * i.item_vector[4]) + 
                            (u.user_vector[6] * i.item_vector[1]) + 
                            (u.user_vector[7] * i.item_vector[2]) + 
                            0.2, 
                            1.0
                        ), 
                        2
                    ) as similarity_match_score,
                    ROUND(
                        LEAST(
                            (u.user_vector[5] * i.item_vector[4]) + 
                            (u.user_vector[6] * i.item_vector[1]) + 
                            (u.user_vector[7] * i.item_vector[2]) + 
                            0.2, 
                            1.0
                        ) * 100, 0
                    ) as match_percentage,
                    CASE 
                        WHEN (u.user_vector[5] * i.item_vector[4]) >= 0.6 THEN '🎯 Khớp tuyệt đối với Profile & Team ' || u.team
                        WHEN (u.user_vector[6] * i.item_vector[1]) >= 0.4 THEN '👍 Phù hợp với định hướng học tập'
                        ELSE '⭐ Gợi ý bổ trợ kiến thức'
                    END as recommendation_reason,
                    CURRENT_TIMESTAMP as calculated_at
                FROM (SELECT * FROM gold_user_profile_vectors WHERE user_id = ?) u
                CROSS JOIN gold_item_profile_vectors i
                ORDER BY similarity_match_score DESC
            """, (user_id,))
        return self._query_to_dict_list("SELECT * FROM gold_vector_recommender_scores")

    # ══════════════════════════════════════════════════════════════════════════════
    # PERSONALIZED LEARNING ENGINE METHODS
    # ══════════════════════════════════════════════════════════════════════════════

    def ingest_learning_event(self, event: Dict[str, Any]):
        """Ingest a learning event into bronze layer."""
        with self.lock:
            try:
                self.conn.execute("""
                    INSERT INTO bronze_learning_events (
                        event_id, event_type, student_id, session_id, course_id,
                        lesson_id, question_id, skill_id, difficulty, correct,
                        attempt_no, response_time_ms, hint_count, metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (event_id) DO NOTHING
                """, (
                    event.get('event_id'),
                    event.get('event_type'),
                    event.get('student_id'),
                    event.get('session_id'),
                    event.get('course_id'),
                    event.get('lesson_id'),
                    event.get('question_id'),
                    event.get('skill_id'),
                    event.get('difficulty'),
                    event.get('correct'),
                    event.get('attempt_no'),
                    event.get('response_time_ms'),
                    event.get('hint_count'),
                    event.get('metadata'),
                    event.get('created_at', datetime.now().isoformat())
                ))
                logger.debug(f"Ingested learning event {event.get('event_id')}")
            except Exception as e:
                logger.error(f"Failed to ingest learning event: {e}")
                raise

    def get_skill_events(self, student_id: int, skill_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        """Get recent learning events for a student+skill."""
        with self.lock:
            try:
                return self._query_to_dict_list("""
                    SELECT
                        event_id,
                        event_type,
                        student_id,
                        skill_id,
                        difficulty,
                        correct,
                        attempt_no,
                        response_time_ms,
                        hint_count,
                        created_at
                    FROM bronze_learning_events
                    WHERE student_id = ? AND skill_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                """, (student_id, skill_id, limit))
            except Exception as e:
                logger.error(f"Failed to get skill events: {e}")
                return []

    def update_learner_skill_state(self, state: Dict[str, Any]):
        """Update or insert learner skill state in gold layer."""
        with self.lock:
            try:
                self.conn.execute("""
                    INSERT INTO gold_learner_skill_states (
                        student_id, skill_id, mastery_score, confidence_score,
                        attempt_count, accuracy, avg_response_time_ms, hint_dependency,
                        recommended_difficulty, last_practiced_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (student_id, skill_id) DO UPDATE SET
                        mastery_score = excluded.mastery_score,
                        confidence_score = excluded.confidence_score,
                        attempt_count = excluded.attempt_count,
                        accuracy = excluded.accuracy,
                        avg_response_time_ms = excluded.avg_response_time_ms,
                        hint_dependency = excluded.hint_dependency,
                        recommended_difficulty = excluded.recommended_difficulty,
                        last_practiced_at = excluded.last_practiced_at,
                        updated_at = excluded.updated_at
                """, (
                    state.get('student_id'),
                    state.get('skill_id'),
                    state.get('mastery_score'),
                    state.get('confidence_score'),
                    state.get('attempt_count'),
                    state.get('accuracy'),
                    state.get('avg_response_time_ms'),
                    state.get('hint_dependency'),
                    state.get('recommended_difficulty'),
                    state.get('last_practiced_at'),
                    state.get('updated_at', datetime.now().isoformat())
                ))
                logger.debug(f"Updated skill state for student {state.get('student_id')}, skill {state.get('skill_id')}")
            except Exception as e:
                logger.error(f"Failed to update learner skill state: {e}")
                raise

    def get_student_skill_states(self, student_id: int, course_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Get all skill states for a student, optionally filtered by course."""
        with self.lock:
            try:
                query = """
                    SELECT
                        student_id,
                        skill_id,
                        mastery_score,
                        confidence_score,
                        attempt_count,
                        accuracy,
                        avg_response_time_ms,
                        hint_dependency,
                        recommended_difficulty,
                        last_practiced_at,
                        updated_at
                    FROM gold_learner_skill_states
                    WHERE student_id = ?
                    ORDER BY mastery_score ASC, last_practiced_at DESC
                """
                return self._query_to_dict_list(query, (student_id,))
            except Exception as e:
                logger.error(f"Failed to get student skill states: {e}")
                return []

    def get_struggling_skills(self, student_id: int, mastery_threshold: float = 0.3) -> List[Dict[str, Any]]:
        """Get skills where student is struggling (mastery < threshold)."""
        with self.lock:
            try:
                return self._query_to_dict_list("""
                    SELECT
                        student_id,
                        skill_id,
                        mastery_score,
                        confidence_score,
                        attempt_count,
                        accuracy,
                        recommended_difficulty
                    FROM gold_learner_skill_states
                    WHERE student_id = ? AND mastery_score < ? AND attempt_count > 0
                    ORDER BY mastery_score ASC
                """, (student_id, mastery_threshold))
            except Exception as e:
                logger.error(f"Failed to get struggling skills: {e}")
                return []

    def get_skills_needing_review(self, student_id: int, days_threshold: int = 7, mastery_threshold: float = 0.8) -> List[Dict[str, Any]]:
        """Get mastered skills that haven't been practiced recently (spaced repetition)."""
        from datetime import timedelta
        cutoff_date = datetime.now() - timedelta(days=days_threshold)

        with self.lock:
            try:
                return self._query_to_dict_list("""
                    SELECT
                        student_id,
                        skill_id,
                        mastery_score,
                        confidence_score,
                        last_practiced_at
                    FROM gold_learner_skill_states
                    WHERE student_id = ?
                      AND mastery_score >= ?
                      AND last_practiced_at < ?
                    ORDER BY last_practiced_at ASC
                """, (student_id, mastery_threshold, cutoff_date.isoformat()))
            except Exception as e:
                logger.error(f"Failed to get skills needing review: {e}")
                return []

    def has_notification_been_sent_recently(self, user_id: int, alert_type: str, node_id: Optional[int], cooldown_hours: int = 240) -> bool:
        from datetime import timedelta
        cutoff_time = datetime.now() - timedelta(hours=cooldown_hours)
        with self.lock:
            try:
                # Global per-user cooldown to prevent sending more than 1 email per cooldown window (default 10 days)
                res = self.conn.execute("""
                    SELECT COUNT(*) FROM sent_notifications
                    WHERE user_id = ? AND sent_at > ?
                """, (user_id, cutoff_time)).fetchone()
                return res[0] > 0 if res else False
            except Exception as e:
                logger.error(f"Error checking sent notifications: {e}")
                return False

    def record_sent_notification(self, user_id: int, alert_type: str, node_id: Optional[int]):
        with self.lock:
            try:
                self.conn.execute("""
                    INSERT INTO sent_notifications (user_id, alert_type, node_id, sent_at)
                    VALUES (?, ?, ?, ?)
                """, (user_id, alert_type, node_id, datetime.now()))
                logger.debug(f"Recorded notification sent to user={user_id}, type={alert_type}, node={node_id}")
            except Exception as e:
                logger.error(f"Error recording sent notification: {e}")

    def export_gold_tables(self) -> Dict[str, str]:
        """Export all Gold views to Parquet files in the gold lakehouse directory."""
        with self.lock:
            try:
                os.makedirs(self.gold_parquet_dir, exist_ok=True)
                tables = [
                    "gold_student_course_metrics", 
                    "gold_concept_struggles", 
                    "gold_user_item_matrix", 
                    "gold_struggle_alerts", 
                    "gold_study_recommendations",
                    "gold_daily_user_logins",
                    "gold_course_discovery_recommendations",
                    "gold_user_profile_vectors",
                    "gold_item_profile_vectors",
                    "gold_vector_recommender_scores"
                ]
                exports = {}
                for t in tables:
                    dest_file = os.path.join(self.gold_parquet_dir, f"{t}.parquet").replace("\\", "/")
                    self.conn.execute(f"COPY (SELECT * FROM {t}) TO '{dest_file}' (FORMAT 'PARQUET', OVERWRITE True)")
                    exports[t] = dest_file
                logger.info("Successfully exported Gold views to Parquet")
                return exports
            except Exception as e:
                logger.error(f"Failed to export Gold views: {e}")
                raise


# Singleton
lakehouse_service = LakehouseService()
