package handler

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"example/hello/internal/repository"
	"example/hello/pkg/ai"
	"github.com/gin-gonic/gin"
)

type inspectionDriver struct{}
type inspectionConn struct{}
type inspectionRows struct{ done bool }

func (inspectionDriver) Open(string) (driver.Conn, error)  { return inspectionConn{}, nil }
func (inspectionConn) Prepare(string) (driver.Stmt, error) { panic("unexpected prepare") }
func (inspectionConn) Close() error                        { return nil }
func (inspectionConn) Begin() (driver.Tx, error)           { panic("unexpected write") }
func (inspectionConn) QueryContext(context.Context, string, []driver.NamedValue) (driver.Rows, error) {
	return &inspectionRows{}, nil
}
func (*inspectionRows) Columns() []string { return make([]string, 17) }
func (*inspectionRows) Close() error      { return nil }
func (r *inspectionRows) Next(values []driver.Value) error {
	if r.done {
		return io.EOF
	}
	r.done = true
	row := []driver.Value{int64(27), "Course", nil, nil, nil, nil, "PUBLISHED", int64(7), time.Now(), time.Now(), nil, int64(1), "PRIVATE", "Owner", "owner@test.invalid", "", int64(1)}
	copy(values, row)
	return nil
}
func init() { sql.Register("index-inspection-owner-test", inspectionDriver{}) }

func TestIndexInspectionAuthorizationAndQueryAllowlist(t *testing.T) {
	calls := 0
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		if r.URL.Path != "/ai/knowledge-nodes/course/27/index-inspection" || r.URL.Query().Get("course_id") != "" || r.URL.Query().Get("user_id") != "" {
			t.Errorf("unsafe query: %s", r.URL)
		}
		if r.URL.Query().Get("content_id") != "100" {
			t.Errorf("missing content filter")
		}
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"chunks":[],"total":0}`)
	}))
	defer upstream.Close()
	t.Setenv("AI_SERVICE_URL", upstream.URL)
	db, err := sql.Open("index-inspection-owner-test", "")
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	h := NewAIHandler(ai.NewClient(), repository.NewCourseRepository(db), nil, nil)
	for _, scenario := range []struct {
		role string
		user int64
		want int
	}{{"TEACHER", 8, 403}, {"STUDENT", 9, 403}, {"TEACHER", 7, 200}, {"ADMIN", 9, 200}} {
		router := gin.New()
		router.Use(func(c *gin.Context) { c.Set("user_id", scenario.user); c.Set("user_role", scenario.role) })
		router.GET("/courses/:courseId/ai/index-inspection", h.InspectCourseIndex)
		w := httptest.NewRecorder()
		router.ServeHTTP(w, httptest.NewRequest("GET", "/courses/27/ai/index-inspection?content_id=100&modality=video_visual&user_id=7&course_id=99", nil))
		if w.Code != scenario.want {
			t.Fatalf("%s/%d: got %d body=%s", scenario.role, scenario.user, w.Code, w.Body.String())
		}
	}
	if calls != 2 {
		t.Fatalf("unauthorized request contacted AI: %d calls", calls)
	}
}
