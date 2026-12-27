package repository

import "context"

const courseSearchAccess = `(
			($2 = 'teacher' AND c.status <> 'ARCHIVED' AND (
				c.created_by = $1 OR EXISTS (
					SELECT 1 FROM course_co_teachers t WHERE t.course_id = c.id AND t.user_id = $1
				)
			))
			OR ($2 = 'student' AND c.status = 'PUBLISHED' AND EXISTS (
				SELECT 1 FROM enrollments e
				WHERE e.course_id = c.id AND e.student_id = $1 AND e.status = 'ACCEPTED'
			))
		)`

type CourseSearchSource struct {
	ID          int64  `json:"id"`
	Title       string `json:"title"`
	IndexFailed bool   `json:"index_failed,omitempty"`
}

// CourseSearchSources resolves the acting membership and visible sources in one
// database snapshot. A nil result means there is no matching course membership.
func (r *CourseRepository) CourseSearchSources(ctx context.Context, courseID, userID int64, role string) ([]CourseSearchSource, error) {
	rows, err := r.db.QueryContext(ctx, `
		SELECT material.id, material.title, COALESCE(material.index_failed, false)
		FROM courses c
		LEFT JOIN LATERAL (
			SELECT sc.id, sc.title, ($2 = 'teacher' AND sc.ai_index_status = 'failed') AS index_failed
			FROM course_sections s
			JOIN section_content sc ON sc.section_id = s.id
			WHERE s.course_id = c.id AND sc.type IN ('TEXT', 'DOCUMENT', 'VIDEO', 'IMAGE')
			  AND ($2 = 'teacher' OR (s.is_published AND sc.is_published))
		) material ON true
		WHERE c.id = $3 AND `+courseSearchAccess+`
		ORDER BY material.id
	`, userID, role, courseID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var sources []CourseSearchSource
	for rows.Next() {
		if sources == nil {
			sources = []CourseSearchSource{}
		}
		var id *int64
		var title *string
		var failed bool
		if err := rows.Scan(&id, &title, &failed); err != nil {
			return nil, err
		}
		if id != nil && title != nil {
			sources = append(sources, CourseSearchSource{ID: *id, Title: *title, IndexFailed: failed})
		}
	}
	return sources, rows.Err()
}

type SearchableCourse struct {
	ID    int64  `json:"id"`
	Title string `json:"title"`
}

func (r *CourseRepository) SearchableCourses(ctx context.Context, userID int64, role string) ([]SearchableCourse, error) {
	rows, err := r.db.QueryContext(ctx, `
        SELECT c.id, c.title FROM courses c WHERE `+courseSearchAccess+`
        ORDER BY lower(c.title), c.id
    `, userID, role)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	result := []SearchableCourse{}
	for rows.Next() {
		var course SearchableCourse
		if err := rows.Scan(&course.ID, &course.Title); err != nil {
			return nil, err
		}
		result = append(result, course)
	}
	return result, rows.Err()
}
