// lms-service/pkg/ai/client.go
// HTTP client for calling the Python ai-service.
// All AI features route through this client.
package ai

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"os"
	"time"

	"example/hello/pkg/logger"
)

// Client is the HTTP client for the ai-service.
type Client struct {
	baseURL    string
	secret     string
	httpClient *http.Client
}

// NewClient creates a new ai-service client.
// baseURL example: "http://ai-service:8000"
func NewClient() *Client {
	baseURL := getEnvOrDefault("AI_SERVICE_URL", "http://ai-service:8000")
	secret := getEnvOrDefault("AI_SERVICE_SECRET", "ai-service-secret-change-me")
	return &Client{
		baseURL: baseURL,
		secret:  secret,
		httpClient: &http.Client{
			Timeout: 600 * time.Second, // quiz gen can take 6+ LLM calls (~60s each)
		},
	}
}

// ── Process Document ──────────────────────────────────────────────────────────

// ProcessDocumentRequest triggers document ingestion in the ai-service.
type ProcessDocumentRequest struct {
	ContentID   int64  `json:"content_id"`
	CourseID    int64  `json:"course_id"`
	NodeID      *int64 `json:"node_id,omitempty"`
	FileURL     string `json:"file_url"`
	ContentType string `json:"content_type"`
}

type ProcessDocumentResponse struct {
	JobID   int    `json:"job_id"`
	Status  string `json:"status"`
	Message string `json:"message"`
}

func (c *Client) ProcessDocument(ctx context.Context, req ProcessDocumentRequest) (*ProcessDocumentResponse, error) {
	var resp ProcessDocumentResponse
	if err := c.post(ctx, "/ai/process-document", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.ProcessDocument: %w", err)
	}
	return &resp, nil
}

// ── Error Diagnosis (Phase 1) ─────────────────────────────────────────────────

// DiagnoseRequest is sent to the ai-service when a student answers incorrectly.
type DiagnoseRequest struct {
	StudentID   int64  `json:"student_id"`
	AttemptID   int64  `json:"attempt_id"`
	QuestionID  int64  `json:"question_id"`
	WrongAnswer string `json:"wrong_answer"`
	CourseID    int64  `json:"course_id"`
	// Enrichment fields - LMS provides these so AI doesn't query LMS DB
	QuestionText  string                   `json:"question_text"`
	QuestionType  string                   `json:"question_type"`
	Explanation   string                   `json:"explanation"`
	CorrectAnswer string                   `json:"correct_answer"`
	AnswerOptions []map[string]interface{} `json:"answer_options"`
	NodeID        *int64                   `json:"node_id,omitempty"`
}

// DiagnoseResponse contains LLM explanation + deep link.
type DiagnoseResponse struct {
	Explanation        string                   `json:"explanation"`
	GapType            string                   `json:"gap_type"`
	KnowledgeGap       string                   `json:"knowledge_gap"`
	StudySuggestion    string                   `json:"study_suggestion"`
	Confidence         float64                  `json:"confidence"`
	SourceChunkID      *int64                   `json:"source_chunk_id"`
	SuggestedDocuments []map[string]interface{} `json:"suggested_documents"`
	Language           string                   `json:"language"`
}

type ChunkItem struct {
	ContentID    *int64 `json:"content_id"`
	CourseID     int64  `json:"course_id"`
	NodeID       *int64 `json:"node_id"`
	ID           int64  `json:"id"`
	ChunkText    string `json:"chunk_text"`
	ChunkIndex   int    `json:"chunk_index"`
	SourceType   string `json:"source_type"`
	PageNumber   *int   `json:"page_number"`
	StartTimeSec *int   `json:"start_time_sec"`
	EndTimeSec   *int   `json:"end_time_sec"`
	Language     string `json:"language"`
}

func (c *Client) DiagnoseError(ctx context.Context, req DiagnoseRequest) (*DiagnoseResponse, error) {
	var resp DiagnoseResponse
	if err := c.post(ctx, "/ai/diagnose", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.DiagnoseError: %w", err)
	}
	return &resp, nil
}

// ── Heatmap ───────────────────────────────────────────────────────────────────

type HeatmapNode struct {
	NodeID        int64   `json:"node_id"`
	NodeName      string  `json:"node_name"`
	NodeNameVI    string  `json:"name_vi"`
	StudentCount  int     `json:"student_count"`
	AvgMastery    float64 `json:"avg_mastery"`
	TotalWrong    int     `json:"total_wrong"`
	TotalAttempts int     `json:"total_attempts"`
	WrongRate     float64 `json:"wrong_rate"`
}

func (c *Client) GetClassHeatmap(ctx context.Context, courseID int64) ([]HeatmapNode, error) {
	var resp []HeatmapNode
	if err := c.get(ctx, fmt.Sprintf("/ai/diagnose/heatmap/class/%d", courseID), &resp); err != nil {
		return nil, fmt.Errorf("ai.GetClassHeatmap: %w", err)
	}
	return resp, nil
}

func (c *Client) GetStudentHeatmap(ctx context.Context, studentID, courseID int64) ([]map[string]interface{}, error) {
	var resp []map[string]interface{}
	path := fmt.Sprintf("/ai/diagnose/heatmap/student/%d/course/%d", studentID, courseID)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetStudentHeatmap: %w", err)
	}
	return resp, nil
}

// ── Quiz Generation (Phase 2) ─────────────────────────────────────────────────

type GenerateQuizRequest struct {
	NodeID            int64    `json:"node_id"`
	CourseID          int64    `json:"course_id"`
	CreatedBy         int64    `json:"created_by"`
	BloomLevels       []string `json:"bloom_levels,omitempty"`
	Language          string   `json:"language"`
	QuestionsPerLevel int      `json:"questions_per_level"`
}

type GenerateQuizResponse struct {
	Generated int    `json:"generated"`
	GenIDs    []int  `json:"gen_ids"`
	Status    string `json:"status"`
	Message   string `json:"message"`
}

func (c *Client) GenerateQuiz(ctx context.Context, req GenerateQuizRequest) (*GenerateQuizResponse, error) {
	var resp GenerateQuizResponse
	if err := c.post(ctx, "/ai/quiz/generate", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.GenerateQuiz: %w", err)
	}
	return &resp, nil
}

func (c *Client) GetDraftQuestions(ctx context.Context, courseID int64, nodeID *int64) ([]map[string]interface{}, error) {
	var resp []map[string]interface{}
	path := fmt.Sprintf("/ai/quiz/drafts/%d", courseID)
	if nodeID != nil {
		path += fmt.Sprintf("?node_id=%d", *nodeID)
	}
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetDraftQuestions: %w", err)
	}
	return resp, nil
}

type ApproveQuestionRequest struct {
	ReviewerID int64  `json:"reviewer_id"`
	QuizID     int64  `json:"quiz_id"`
	ReviewNote string `json:"review_note"`
}

// ApproveQuestionResponse is the structured response from the AI service
// containing the full question data that LMS needs to insert into quiz_questions.
type ApproveQuestionResponse struct {
	GenID         int64                    `json:"gen_id"`
	QuizID        int64                    `json:"quiz_id"`
	QuestionText  string                   `json:"question_text"`
	QuestionType  string                   `json:"question_type"`
	Explanation   string                   `json:"explanation"`
	AnswerOptions []map[string]interface{} `json:"answer_options"`
	NodeID        *int64                   `json:"node_id"`
	BloomLevel    string                   `json:"bloom_level"`
	SourceChunkID *int64                   `json:"source_chunk_id"`
	Language      string                   `json:"language"`
}

func (c *Client) ApproveQuestion(ctx context.Context, genID int64, req ApproveQuestionRequest) (*ApproveQuestionResponse, error) {
	var resp ApproveQuestionResponse
	if err := c.post(ctx, fmt.Sprintf("/ai/quiz/%d/approve", genID), req, &resp); err != nil {
		return nil, fmt.Errorf("ai.ApproveQuestion: %w", err)
	}
	return &resp, nil
}

// PublishQuestion notifies AI that LMS has successfully created the quiz_question.
func (c *Client) PublishQuestion(ctx context.Context, genID int64, quizQuestionID int64) error {
	var resp map[string]interface{}
	body := map[string]int64{"quiz_question_id": quizQuestionID}
	return c.post(ctx, fmt.Sprintf("/ai/quiz/%d/publish", genID), body, &resp)
}

type RejectQuestionRequest struct {
	ReviewerID int64  `json:"reviewer_id"`
	ReviewNote string `json:"review_note"`
}

func (c *Client) RejectQuestion(ctx context.Context, genID int64, req RejectQuestionRequest) error {
	var resp map[string]interface{}
	return c.post(ctx, fmt.Sprintf("/ai/quiz/%d/reject", genID), req, &resp)
}

// ── Quiz Smart Parse ───────────────────────────────────────────────────────────

// ParseQuizTextRequest is sent to ai-service to parse raw text into quiz questions.
type ParseQuizTextRequest struct {
	RawText           string `json:"raw_text"`
	PointsPerQuestion int    `json:"points_per_question"`
	Language          string `json:"language"`
}

// ParseQuizTextResponse contains the parsed questions list.
type ParseQuizTextResponse struct {
	Questions []map[string]interface{} `json:"questions"`
	Count     int                      `json:"count"`
	Status    string                   `json:"status"`
}

// ParseQuizText calls the AI service to parse raw text into structured quiz questions.
// This is a synchronous call (fast LLM parse, typically 2-6 seconds).
func (c *Client) ParseQuizText(ctx context.Context, req ParseQuizTextRequest) (*ParseQuizTextResponse, error) {
	ctxWithTimeout, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	var resp ParseQuizTextResponse
	if err := c.post(ctxWithTimeout, "/ai/quiz/parse-text", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.ParseQuizText: %w", err)
	}
	return &resp, nil
}

// ── Spaced Repetition (Phase 2) ────────────────────────────────────────────────

type RecordReviewRequest struct {
	EventID    string `json:"event_id,omitempty"`
	StudentID  int64  `json:"student_id"`
	QuestionID int64  `json:"question_id"`
	CourseID   int64  `json:"course_id"`
	NodeID     *int64 `json:"node_id,omitempty"`
	Quality    int    `json:"quality"` // 0-5
}

func (c *Client) RecordReviewResponse(ctx context.Context, req RecordReviewRequest) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.post(ctx, "/ai/spaced-repetition/record", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.RecordReviewResponse: %w", err)
	}
	return resp, nil
}

func (c *Client) GetDueReviews(ctx context.Context, studentID, courseID int64, limit int) ([]map[string]interface{}, error) {
	var resp []map[string]interface{}
	path := fmt.Sprintf("/ai/spaced-repetition/due/student/%d/course/%d?limit=%d", studentID, courseID, limit)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetDueReviews: %w", err)
	}
	return resp, nil
}

func (c *Client) GetReviewStats(ctx context.Context, studentID, courseID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	path := fmt.Sprintf("/ai/spaced-repetition/stats/student/%d/course/%d", studentID, courseID)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetReviewStats: %w", err)
	}
	return resp, nil
}

func (c *Client) GetTotalDueReviews(ctx context.Context, studentID int64) (int, error) {
	var resp struct {
		DueToday int `json:"due_today"`
	}
	path := fmt.Sprintf("/ai/spaced-repetition/stats/student/%d/due-today", studentID)
	if err := c.get(ctx, path, &resp); err != nil {
		return 0, fmt.Errorf("ai.GetTotalDueReviews: %w", err)
	}
	return resp.DueToday, nil
}

// ── Knowledge Nodes ────────────────────────────────────────────────────────────

type GenerateFlashcardsRequest struct {
	StudentID      int64    `json:"student_id"`
	NodeID         *int64   `json:"node_id,omitempty"`
	LessonID       *int64   `json:"lesson_id,omitempty"`
	ContentID      *int64   `json:"content_id,omitempty"`
	CourseID       int64    `json:"course_id"`
	TextChunk      string   `json:"text_chunk,omitempty"`
	Count          int      `json:"count"`
	ExistingFronts []string `json:"existing_fronts,omitempty"`
}

type BulkSaveFlashcardsRequest struct {
	StudentID  int64                    `json:"student_id"`
	CourseID   int64                    `json:"course_id"`
	NodeID     *int64                   `json:"node_id,omitempty"`
	LessonID   *int64                   `json:"lesson_id,omitempty"`
	ContentID  *int64                   `json:"content_id,omitempty"`
	Flashcards []map[string]interface{} `json:"flashcards"`
}

type AIFlashcard struct {
	ID        int64     `json:"id"`
	CourseID  int64     `json:"course_id"`
	NodeID    *int64    `json:"node_id"`
	LessonID  *int64    `json:"lesson_id"`
	ContentID *int64    `json:"content_id"`
	FrontText string    `json:"front_text"`
	BackText  string    `json:"back_text"`
	Status    string    `json:"status"`
	CreatedAt time.Time `json:"created_at"`
}

type GenerateFlashcardsResponse struct {
	Flashcards []AIFlashcard `json:"flashcards"`
}

type FlashcardListResponse struct {
	Flashcards []AIFlashcard `json:"flashcards"`
}

func (c *Client) GenerateFlashcards(ctx context.Context, req GenerateFlashcardsRequest) (*GenerateFlashcardsResponse, error) {
	var resp GenerateFlashcardsResponse
	if err := c.post(ctx, "/ai/flashcards/generate", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.GenerateFlashcards: %w", err)
	}
	return &resp, nil
}

func (c *Client) BulkSaveFlashcards(ctx context.Context, req BulkSaveFlashcardsRequest) (*GenerateFlashcardsResponse, error) {
	var resp GenerateFlashcardsResponse
	if err := c.post(ctx, "/ai/flashcards/bulk-save", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.BulkSaveFlashcards: %w", err)
	}
	return &resp, nil
}

func (c *Client) GetDueFlashcards(ctx context.Context, studentID, courseID int64) ([]map[string]interface{}, error) {
	var resp []map[string]interface{}
	path := fmt.Sprintf("/ai/flashcards/due/student/%d/course/%d", studentID, courseID)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetDueFlashcards: %w", err)
	}
	return resp, nil
}

func (c *Client) ListFlashcards(ctx context.Context, studentID, courseID int64, nodeID, lessonID, contentID *int64) (*FlashcardListResponse, error) {
	path := fmt.Sprintf("/ai/flashcards/list?student_id=%d&course_id=%d", studentID, courseID)
	if nodeID != nil {
		path += fmt.Sprintf("&node_id=%d", *nodeID)
	}
	if lessonID != nil {
		path += fmt.Sprintf("&lesson_id=%d", *lessonID)
	}
	if contentID != nil {
		path += fmt.Sprintf("&content_id=%d", *contentID)
	}
	var resp FlashcardListResponse
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetFlashcards: %w", err)
	}
	return &resp, nil
}

type ReviewFlashcardRequest struct {
	StudentID   int64 `json:"student_id"`
	FlashcardID int64 `json:"flashcard_id"`
	Quality     int   `json:"quality"`
}

func (c *Client) ReviewFlashcard(ctx context.Context, req ReviewFlashcardRequest) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.post(ctx, "/ai/flashcards/review", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.ReviewFlashcard: %w", err)
	}
	return resp, nil
}

type AIFlashcardStats struct {
	TotalActive   int     `json:"total_active"`
	TotalMastered int     `json:"total_mastered"`
	TotalLearning int     `json:"total_learning"`
	TotalNew      int     `json:"total_new"`
	DueToday      int     `json:"due_today"`
	Upcoming7d    int     `json:"upcoming_7d"`
	AvgEasiness   float64 `json:"avg_easiness"`
	ReviewedToday int     `json:"reviewed_today"`
	TotalReviews  int     `json:"total_reviews"`
}

type AISpacedRepQuizStats struct {
	TotalTracked int     `json:"total_tracked"`
	DueToday     int     `json:"due_today"`
	Mastered     int     `json:"mastered"`
	AvgQuality   float64 `json:"avg_quality"`
}

type AIStudentSummary struct {
	FlashcardStats     AIFlashcardStats     `json:"flashcard_stats"`
	SpacedRepQuizStats AISpacedRepQuizStats `json:"spaced_rep_quiz_stats"`
}

func (c *Client) GetStudentAnalyticsSummary(ctx context.Context, studentID, courseID int64) (*AIStudentSummary, error) {
	var resp AIStudentSummary
	path := fmt.Sprintf("/ai/flashcards/student-summary?student_id=%d&course_id=%d", studentID, courseID)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetStudentAnalyticsSummary: %w", err)
	}
	return &resp, nil
}

// ── Knowledge Nodes ────────────────────────────────────────────────────────────

type CreateNodeRequest struct {
	CourseID    int64  `json:"course_id"`
	Name        string `json:"name"`
	NameVI      string `json:"name_vi,omitempty"`
	NameEN      string `json:"name_en,omitempty"`
	Description string `json:"description,omitempty"`
	ParentID    *int64 `json:"parent_id,omitempty"`
	OrderIndex  int    `json:"order_index"`
}

func (c *Client) CreateKnowledgeNode(ctx context.Context, req CreateNodeRequest) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.post(ctx, "/ai/knowledge-nodes", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.CreateKnowledgeNode: %w", err)
	}
	return resp, nil
}

func (c *Client) ListKnowledgeNodes(ctx context.Context, courseID int64) ([]map[string]interface{}, error) {
	var resp []map[string]interface{}
	if err := c.get(ctx, fmt.Sprintf("/ai/knowledge-nodes/course/%d", courseID), &resp); err != nil {
		return nil, fmt.Errorf("ai.ListKnowledgeNodes: %w", err)
	}
	return resp, nil
}

// AutoIndexRequest triggers auto-indexing for a content item.
type AutoIndexRequest struct {
	ContentID   int64  `json:"content_id"`
	CourseID    int64  `json:"course_id"`
	FileURL     string `json:"file_url"`
	ContentType string `json:"content_type"`
}

// AutoIndexTextRequest triggers auto-indexing for TEXT content.
type AutoIndexTextRequest struct {
	ContentID   int64  `json:"content_id"`
	CourseID    int64  `json:"course_id"`
	Title       string `json:"title"`
	TextContent string `json:"text_content"`
}

type AutoIndexResponse struct {
	JobID     string `json:"job_id"`
	ContentID int64  `json:"content_id"`
	Status    string `json:"status"`
	Message   string `json:"message"`
}

type AutoIndexStatus struct {
	ContentID     int64  `json:"content_id"`
	Status        string `json:"status"` // queued|processing|indexed|failed
	NodesCreated  int    `json:"nodes_created"`
	ChunksCreated int    `json:"chunks_created"`
	Error         string `json:"error,omitempty"`
}

type WeaknessNode struct {
	NodeID         int64   `json:"node_id"`
	NodeName       string  `json:"node_name"`
	NameVI         string  `json:"name_vi"`
	WrongCount     int     `json:"wrong_count"`
	TotalAttempt   int     `json:"total_attempts"`
	MasteryLevel   float64 `json:"mastery_level"`
	StatusLevel    string  `json:"status_level"`
	FlashcardCount int     `json:"flashcard_count"`
}

// AutoIndex triggers the auto-index pipeline for file content.
func (c *Client) AutoIndex(ctx context.Context, req AutoIndexRequest) (*AutoIndexResponse, error) {
	var resp AutoIndexResponse
	if err := c.post(ctx, "/ai/auto-index", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.AutoIndex: %w", err)
	}
	return &resp, nil
}

// AutoIndexText triggers auto-indexing for TEXT content.
func (c *Client) AutoIndexText(ctx context.Context, req AutoIndexTextRequest) (*AutoIndexResponse, error) {
	var resp AutoIndexResponse
	if err := c.post(ctx, "/ai/auto-index/text", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.AutoIndexText: %w", err)
	}
	return &resp, nil
}

// GetAutoIndexStatus polls the auto-index job status.
func (c *Client) GetAutoIndexStatus(ctx context.Context, contentID int64) (*AutoIndexStatus, error) {
	var resp AutoIndexStatus
	path := fmt.Sprintf("/ai/auto-index/%d/status", contentID)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetAutoIndexStatus: %w", err)
	}
	return &resp, nil
}

// BatchGetAutoIndexStatus fetches index status for multiple content IDs
// in a single round-trip. Returns a map keyed by content_id string.
func (c *Client) BatchGetAutoIndexStatus(ctx context.Context, contentIDs []int64) (map[string]*AutoIndexStatus, error) {
	body := map[string][]int64{"content_ids": contentIDs}
	var resp map[string]*AutoIndexStatus
	if err := c.post(ctx, "/ai/auto-index/batch-status", body, &resp); err != nil {
		return nil, fmt.Errorf("ai.BatchGetAutoIndexStatus: %w", err)
	}
	return resp, nil
}

func (c *Client) GetNodeChunks(ctx context.Context, courseID, nodeID int64, limit int) ([]ChunkItem, error) {
	var resp []ChunkItem
	err := c.get(ctx, fmt.Sprintf("/ai/knowledge-nodes/%d/chunks?limit=%d&course_id=%d", nodeID, limit, courseID), &resp)
	return resp, err
}

// InspectCourseIndex returns a bounded inventory owned by the AI service.
func (c *Client) InspectCourseIndex(ctx context.Context, courseID int64, query string) (map[string]interface{}, error) {
	var result map[string]interface{}
	err := c.get(ctx, fmt.Sprintf("/ai/knowledge-nodes/course/%d/index-inspection?%s", courseID, query), &result)
	return result, err
}

// KnowledgeGraphNode represents a node in the knowledge graph.
type KnowledgeGraphNode struct {
	ID                 int64  `json:"id"`
	Name               string `json:"name"`
	NameVI             string `json:"name_vi"`
	NameEN             string `json:"name_en"`
	Description        string `json:"description"`
	SourceContentID    *int64 `json:"source_content_id"`
	SourceContentTitle string `json:"source_content_title"`
	CourseID           *int64 `json:"course_id"`
	AutoGenerated      bool   `json:"auto_generated"`
	ChunkCount         int    `json:"chunk_count"`
	Level              int    `json:"level"`
}

// KnowledgeGraphEdge represents a directed edge in the knowledge graph.
type KnowledgeGraphEdge struct {
	Source        int64   `json:"source"`
	Target        int64   `json:"target"`
	RelationType  string  `json:"relation_type"`
	Strength      float64 `json:"strength"`
	AutoGenerated bool    `json:"auto_generated"`
}

type KnowledgeGraphResponse struct {
	CourseID int64                `json:"course_id"`
	Nodes    []KnowledgeGraphNode `json:"nodes"`
	Edges    []KnowledgeGraphEdge `json:"edges"`
}

// GetKnowledgeGraph returns the full knowledge graph for a course.
func (c *Client) GetKnowledgeGraph(ctx context.Context, courseID int64) (*KnowledgeGraphResponse, error) {
	var resp KnowledgeGraphResponse
	if err := c.get(ctx, fmt.Sprintf("/ai/knowledge-graph/%d", courseID), &resp); err != nil {
		return nil, fmt.Errorf("ai.GetKnowledgeGraph: %w", err)
	}
	return &resp, nil
}

// GetGlobalKnowledgeGraph returns the full knowledge graph across all courses.
func (c *Client) GetGlobalKnowledgeGraph(ctx context.Context, minStrength float64, limit int) (*KnowledgeGraphResponse, error) {
	var resp KnowledgeGraphResponse
	path := fmt.Sprintf("/ai/knowledge-graph/global?min_strength=%f&limit=%d", minStrength, limit)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetGlobalKnowledgeGraph: %w", err)
	}
	return &resp, nil
}

// ── Micro-Lessons ─────────────────────────────────────────────────────────────

// GenerateMicroLessonsRequest tells the AI service to start generating
// bite-sized lessons for an already-uploaded source file.
type GenerateMicroLessonsRequest struct {
	JobID           int64  `json:"job_id"`
	CourseID        int64  `json:"course_id"`
	SectionID       *int64 `json:"section_id,omitempty"`
	SourceContentID *int64 `json:"source_content_id,omitempty"`
	SourceFilePath  string `json:"source_file_path"`
	SourceFileType  string `json:"source_file_type,omitempty"`
	TargetMinutes   int    `json:"target_minutes"`
	Language        string `json:"language"`
}

type GenerateMicroLessonsFromYouTubeRequest struct {
	JobID           int64  `json:"job_id"`
	CourseID        int64  `json:"course_id"`
	SectionID       *int64 `json:"section_id,omitempty"`
	SourceContentID *int64 `json:"source_content_id,omitempty"`
	YouTubeURL      string `json:"youtube_url"`
	TargetMinutes   int    `json:"target_minutes"`
	Language        string `json:"language"`
}

type GenerateMicroLessonsResponse struct {
	JobID  int64  `json:"job_id"`
	Status string `json:"status"`
}

// GenerateMicroLessons fires the file-based micro-lesson pipeline.
func (c *Client) GenerateMicroLessons(ctx context.Context, req GenerateMicroLessonsRequest) (*GenerateMicroLessonsResponse, error) {
	var resp GenerateMicroLessonsResponse
	if err := c.post(ctx, "/ai/micro-lessons/generate", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.GenerateMicroLessons: %w", err)
	}
	return &resp, nil
}

// ── Concept Check (Quick Action Panel) ────────────────────────────────────────

// ConceptCheckRequest asks the AI service for 1–2 ultra-short MCQ
// questions grounded in the supplied micro-lesson text or knowledge node.
type ConceptCheckRequest struct {
	TextChunk string `json:"text_chunk,omitempty"`
	NodeID    *int64 `json:"node_id,omitempty"`
	CourseID  *int64 `json:"course_id,omitempty"`
	Count     int    `json:"count"`
	Language  string `json:"language"`
}

type ConceptCheckOption struct {
	Text        string `json:"text"`
	IsCorrect   bool   `json:"is_correct"`
	Explanation string `json:"explanation"`
}

type ConceptCheckQuestion struct {
	QuestionText  string               `json:"question_text"`
	QuestionType  string               `json:"question_type"`
	AnswerOptions []ConceptCheckOption `json:"answer_options"`
}

type ConceptCheckResponse struct {
	NodeID    *int64                 `json:"node_id"`
	Questions []ConceptCheckQuestion `json:"questions"`
}

// GenerateConceptCheck fans out to the AI service to build a quick-check
// quiz for the Quick Action Panel.
func (c *Client) GenerateConceptCheck(ctx context.Context, req ConceptCheckRequest) (*ConceptCheckResponse, error) {
	if req.Count <= 0 {
		req.Count = 2
	}
	if req.Language == "" {
		req.Language = "vi"
	}
	var resp ConceptCheckResponse
	if err := c.post(ctx, "/ai/concept-check/generate", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.GenerateConceptCheck: %w", err)
	}
	return &resp, nil
}

// GenerateMicroLessonsFromYouTube fires the YouTube transcript micro-lesson pipeline.
func (c *Client) GenerateMicroLessonsFromYouTube(ctx context.Context, req GenerateMicroLessonsFromYouTubeRequest) (*GenerateMicroLessonsResponse, error) {
	var resp GenerateMicroLessonsResponse
	if err := c.post(ctx, "/ai/micro-lessons/generate-youtube", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.GenerateMicroLessonsFromYouTube: %w", err)
	}
	return &resp, nil
}

// LinkGlobalGraph triggers a system-wide knowledge graph maintenance task via Kafka command.
func (c *Client) LinkGlobalGraph(ctx context.Context) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.post(ctx, "/ai/knowledge-graph/link-global", nil, &resp); err != nil {
		return nil, fmt.Errorf("ai.LinkGlobalGraph: %w", err)
	}
	return resp, nil
}

// PreviewGraphConsolidation returns the dry-run merge plan for a course.
func (c *Client) PreviewGraphConsolidation(ctx context.Context, courseID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	path := fmt.Sprintf("/ai/knowledge-graph/%d/consolidate/preview", courseID)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.PreviewGraphConsolidation: %w", err)
	}
	return resp, nil
}

// TriggerGraphConsolidation enqueues a "Compact Graph" Kafka command for a course.
func (c *Client) TriggerGraphConsolidation(ctx context.Context, courseID int64, triggeredBy int64, selectedSurvivorIDs []int64) (map[string]interface{}, error) {
	body := map[string]interface{}{
		"triggered_by":          triggeredBy,
		"selected_survivor_ids": selectedSurvivorIDs,
	}
	var resp map[string]interface{}
	path := fmt.Sprintf("/ai/knowledge-graph/%d/consolidate", courseID)
	if err := c.post(ctx, path, body, &resp); err != nil {
		return nil, fmt.Errorf("ai.TriggerGraphConsolidation: %w", err)
	}
	return resp, nil
}

// DeleteKnowledgeNode removes an auto-generated node.
func (c *Client) DeleteKnowledgeNode(ctx context.Context, nodeID int64) error {
	var resp map[string]interface{}
	return c.delete(ctx, fmt.Sprintf("/ai/knowledge-graph/node/%d", nodeID), &resp)
}

// DeleteCourseIndex removes every indexed artifact owned by a course.
func (c *Client) DeleteCourseIndex(ctx context.Context, courseID int64) error {
	var resp map[string]interface{}
	return c.delete(ctx, fmt.Sprintf("/ai/auto-index/course/%d", courseID), &resp)
}

// DeleteContentIndex removes every chunk and knowledge node sourced from one content item.
func (c *Client) DeleteContentIndex(ctx context.Context, contentID int64) error {
	var resp map[string]interface{}
	return c.delete(ctx, fmt.Sprintf("/ai/auto-index/content/%d", contentID), &resp)
}

// LinkIsolatedNodes triggers an async Kafka job to find zero-edge nodes in a
// course and connect them via LLM-enriched similarity matching.
// Returns immediately (202) with a job_id; completion is pushed via ai.graph.status.
func (c *Client) LinkIsolatedNodes(ctx context.Context, courseID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	path := fmt.Sprintf("/ai/knowledge-graph/%d/link-isolated", courseID)
	if err := c.post(ctx, path, nil, &resp); err != nil {
		return nil, fmt.Errorf("ai.LinkIsolatedNodes: %w", err)
	}
	return resp, nil
}

// GetLinkIsolatedStatus checks the current status of the link-isolated job for a course.
func (c *Client) GetLinkIsolatedStatus(ctx context.Context, courseID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	path := fmt.Sprintf("/ai/knowledge-graph/%d/link-isolated/status", courseID)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetLinkIsolatedStatus: %w", err)
	}
	return resp, nil
}

// LinkAllNodes triggers an async Kafka job to scan all nodes in a course,
// connect disjoint components/clusters and low-connectivity nodes via LLM enrichment.
// Returns immediately (202) with a job_id; completion is pushed via ai.graph.status.
func (c *Client) LinkAllNodes(ctx context.Context, courseID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	path := fmt.Sprintf("/ai/knowledge-graph/%d/link-all", courseID)
	if err := c.post(ctx, path, nil, &resp); err != nil {
		return nil, fmt.Errorf("ai.LinkAllNodes: %w", err)
	}
	return resp, nil
}

// GetLinkAllStatus checks the current status of the full graph linking job for a course.
func (c *Client) GetLinkAllStatus(ctx context.Context, courseID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	path := fmt.Sprintf("/ai/knowledge-graph/%d/link-all/status", courseID)
	if err := c.get(ctx, path, &resp); err != nil {
		return nil, fmt.Errorf("ai.GetLinkAllStatus: %w", err)
	}
	return resp, nil
}

// GraphEdgeRequest is the payload for creating or updating a graph edge.
type GraphEdgeRequest struct {
	SourceNodeID  int64   `json:"source_node_id"`
	TargetNodeID  int64   `json:"target_node_id"`
	RelationType  string  `json:"relation_type"` // prerequisite|extends|related|equivalent|contrasts_with
	Strength      float64 `json:"strength"`
	Reason        string  `json:"reason,omitempty"`
	Bidirectional bool    `json:"bidirectional"`
}

// GraphEdgeResponse is returned after a successful upsert.
type GraphEdgeResponse struct {
	SourceNodeID  int64   `json:"source_node_id"`
	TargetNodeID  int64   `json:"target_node_id"`
	RelationType  string  `json:"relation_type"`
	Strength      float64 `json:"strength"`
	AutoGenerated bool    `json:"auto_generated"`
}

// UpsertGraphEdge creates a new edge or updates the relation_type/strength of an
// existing edge. Idempotent: same (source, target, relation_type) → UPDATE.
func (c *Client) UpsertGraphEdge(ctx context.Context, req GraphEdgeRequest) (*GraphEdgeResponse, error) {
	var resp GraphEdgeResponse
	if err := c.post(ctx, "/ai/knowledge-graph/edge", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.UpsertGraphEdge: %w", err)
	}
	return &resp, nil
}

// DeleteGraphEdge removes a specific edge (or all edges between a pair if
// RelationType is empty) from PG and Neo4j.
func (c *Client) DeleteGraphEdge(ctx context.Context, sourceID, targetID int64, relationType string) error {
	body := map[string]interface{}{
		"source_node_id": sourceID,
		"target_node_id": targetID,
	}
	if relationType != "" {
		body["relation_type"] = relationType
	}
	var resp map[string]interface{}
	return c.deleteWithBody(ctx, "/ai/knowledge-graph/edge", body, &resp)
}

func (c *Client) delete(ctx context.Context, path string, result interface{}) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodDelete, c.baseURL+path, nil)
	if err != nil {
		return err
	}
	req.Header.Set("X-AI-Secret", c.secret)

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("ai-service DELETE %s: %w", path, err)
	}
	defer resp.Body.Close()

	return c.decodeResponse(resp, path, result)
}

// GetStudentWeaknesses calls the AI service heatmap endpoint and transforms
// the response into weakness nodes with status labels.
// AI service owns student_knowledge_progress - LMS never queries it directly.
func (c *Client) GetStudentWeaknesses(ctx context.Context, studentID, courseID int64) ([]WeaknessNode, error) {
	raw, err := c.GetStudentHeatmap(ctx, studentID, courseID)
	if err != nil {
		return nil, fmt.Errorf("ai.GetStudentWeaknesses: %w", err)
	}

	nodes := make([]WeaknessNode, 0, len(raw))
	for _, r := range raw {
		mastery := GetFloatField(r, "mastery_level")
		wrongCount := GetIntField(r, "wrong_count")
		totalAttempt := GetIntField(r, "total_attempts")
		nodeID := GetInt64Field(r, "node_id")
		flashcardCount := GetIntField(r, "flashcard_count")

		// Map mastery_level to Vietnamese status label
		statusLevel := "Rất tốt"
		switch {
		case mastery < 0.4:
			statusLevel = "Cần cải thiện"
		case mastery < 0.6:
			statusLevel = "Yếu"
		case mastery < 0.8:
			statusLevel = "TB"
		}

		nodes = append(nodes, WeaknessNode{
			NodeID:         nodeID,
			NodeName:       GetStringField(r, "node_name"),
			NameVI:         GetStringField(r, "name_vi"),
			WrongCount:     wrongCount,
			TotalAttempt:   totalAttempt,
			MasteryLevel:   mastery,
			StatusLevel:    statusLevel,
			FlashcardCount: flashcardCount,
		})
	}
	return nodes, nil
}

// GetIntField safely extracts an int from map[string]interface{}
func GetIntField(m map[string]interface{}, key string) int {
	if v, ok := m[key]; ok {
		switch tv := v.(type) {
		case float64:
			return int(tv)
		case int:
			return tv
		case int64:
			return int(tv)
		}
	}
	return 0
}

// GetInt64Field safely extracts an int64 from map[string]interface{}
func GetInt64Field(m map[string]interface{}, key string) int64 {
	if v, ok := m[key]; ok {
		switch tv := v.(type) {
		case float64:
			return int64(tv)
		case int:
			return int64(tv)
		case int64:
			return tv
		}
	}
	return 0
}

// GetFloatField safely extracts a float64 from map[string]interface{}
func GetFloatField(m map[string]interface{}, key string) float64 {
	if v, ok := m[key].(float64); ok {
		return v
	}
	return 0
}

// GetStringField safely extracts a string from a map[string]interface{}
func GetStringField(m map[string]interface{}, key string) string {
	if v, ok := m[key].(string); ok {
		return v
	}
	return ""
}

// ── Micro-Quizzes ─────────────────────────────────────────────────────────────

// GenerateMicroQuizzesRequest tells the AI service to start generating
// node-comprehensive quizzes for an already-uploaded source file.
type GenerateMicroQuizzesRequest struct {
	JobID           int64  `json:"job_id"`
	CourseID        int64  `json:"course_id"`
	SectionID       *int64 `json:"section_id,omitempty"`
	SourceContentID *int64 `json:"source_content_id,omitempty"`
	SourceFilePath  string `json:"source_file_path"`
	SourceFileType  string `json:"source_file_type,omitempty"`
	Language        string `json:"language"`
}

type GenerateMicroQuizzesFromYouTubeRequest struct {
	JobID           int64  `json:"job_id"`
	CourseID        int64  `json:"course_id"`
	SectionID       *int64 `json:"section_id,omitempty"`
	SourceContentID *int64 `json:"source_content_id,omitempty"`
	YouTubeURL      string `json:"youtube_url"`
	Language        string `json:"language"`
}

type GenerateMicroQuizzesResponse struct {
	JobID  int64  `json:"job_id"`
	Status string `json:"status"`
}

// GenerateMicroQuizzes fires the file-based micro-quiz pipeline.
func (c *Client) GenerateMicroQuizzes(ctx context.Context, req GenerateMicroQuizzesRequest) (*GenerateMicroQuizzesResponse, error) {
	var resp GenerateMicroQuizzesResponse
	if err := c.post(ctx, "/ai/micro-quizzes/generate", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.GenerateMicroQuizzes: %w", err)
	}
	return &resp, nil
}

// GenerateMicroQuizzesFromYouTube fires the YouTube-based micro-quiz pipeline.
func (c *Client) GenerateMicroQuizzesFromYouTube(ctx context.Context, req GenerateMicroQuizzesFromYouTubeRequest) (*GenerateMicroQuizzesResponse, error) {
	var resp GenerateMicroQuizzesResponse
	if err := c.post(ctx, "/ai/micro-quizzes/generate-youtube", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.GenerateMicroQuizzesFromYouTube: %w", err)
	}
	return &resp, nil
}

// ── Section Overview ──────────────────────────────────────────────────────────

// GenerateSectionOverviewRequest triggers section overview generation in ai-service.
type GenerateSectionOverviewRequest struct {
	JobID         int64                        `json:"job_id"`
	SectionID     int64                        `json:"section_id"`
	CourseID      int64                        `json:"course_id"`
	QuestionCount int                          `json:"question_count"`
	Language      string                       `json:"language"`
	ContentsInfo  []SectionOverviewContentInfo `json:"contents_info"`
}

// SectionOverviewContentInfo describes one indexed content in a section.
type SectionOverviewContentInfo struct {
	ContentID   int64  `json:"content_id"`
	Title       string `json:"title"`
	ContentType string `json:"content_type"`
	Description string `json:"description"`
}

// GenerateSectionOverviewResponse is the AI service response.
type GenerateSectionOverviewResponse struct {
	JobID  int64  `json:"job_id"`
	Status string `json:"status"`
}

// GenerateSectionOverview fires the section overview pipeline.
func (c *Client) GenerateSectionOverview(ctx context.Context, req GenerateSectionOverviewRequest) (*GenerateSectionOverviewResponse, error) {
	var resp GenerateSectionOverviewResponse
	if err := c.post(ctx, "/ai/section-overview/generate", req, &resp); err != nil {
		return nil, fmt.Errorf("ai.GenerateSectionOverview: %w", err)
	}
	return &resp, nil
}

// CourseBlueprint calls are intentionally proxied through LMS. The browser
// never receives the AI service secret or gets to choose an owner id.
func (c *Client) CreateCourseBlueprint(ctx context.Context, payload map[string]interface{}) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.post(ctx, "/ai/course-blueprints", payload, &resp); err != nil {
		return nil, err
	}
	return resp, nil
}

// SuggestCompetencies returns an AI-generated draft only. The LMS caller must
// present it for human review and explicitly persist approved items.
func (c *Client) SuggestCompetencies(ctx context.Context, payload map[string]interface{}) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.post(ctx, "/ai/competency-suggestions", payload, &resp); err != nil {
		return nil, err
	}
	return resp, nil
}

func (c *Client) GetCourseBlueprint(ctx context.Context, id string, ownerID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.get(ctx, fmt.Sprintf("/ai/course-blueprints/%s?owner_id=%d", id, ownerID), &resp); err != nil {
		return nil, err
	}
	return resp, nil
}

func (c *Client) UpdateCourseBlueprint(ctx context.Context, id string, payload map[string]interface{}) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.put(ctx, "/ai/course-blueprints/"+id, payload, &resp); err != nil {
		return nil, err
	}
	return resp, nil
}

func (c *Client) ApproveCourseBlueprint(ctx context.Context, id string, ownerID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.post(ctx, "/ai/course-blueprints/"+id+"/approve", map[string]int64{"owner_id": ownerID}, &resp); err != nil {
		return nil, err
	}
	return resp, nil
}

func (c *Client) MarkCourseBlueprintApplied(ctx context.Context, id string, ownerID, courseID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.post(ctx, "/ai/course-blueprints/"+id+"/applied", map[string]int64{"owner_id": ownerID, "course_id": courseID}, &resp); err != nil {
		return nil, err
	}
	return resp, nil
}

func (c *Client) CancelCourseBlueprint(ctx context.Context, id string, ownerID int64, result interface{}) error {
	return c.post(ctx, "/ai/course-blueprints/"+id+"/cancel", map[string]int64{"owner_id": ownerID}, result)
}

func (c *Client) CreateMaterialRouting(ctx context.Context, payload map[string]interface{}) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.post(ctx, "/ai/course-material-routing", payload, &resp); err != nil {
		return nil, err
	}
	return resp, nil
}

func (c *Client) GetMaterialRouting(ctx context.Context, id string, ownerID int64) (map[string]interface{}, error) {
	var resp map[string]interface{}
	if err := c.get(ctx, fmt.Sprintf("/ai/course-material-routing/%s?owner_id=%d", id, ownerID), &resp); err != nil {
		return nil, err
	}
	return resp, nil
}

// ── HTTP helpers ──────────────────────────────────────────────────────────────

func (c *Client) deleteWithBody(ctx context.Context, path string, body, result interface{}) error {
	b, err := json.Marshal(body)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodDelete, c.baseURL+path, bytes.NewReader(b))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-AI-Secret", c.secret)

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("ai-service DELETE %s: %w", path, err)
	}
	defer resp.Body.Close()
	return c.decodeResponse(resp, path, result)
}

func (c *Client) post(ctx context.Context, path string, body, result interface{}) error {
	b, err := json.Marshal(body)
	if err != nil {
		return err
	}

	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.baseURL+path, bytes.NewReader(b))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-AI-Secret", c.secret)

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("ai-service POST %s: %w", path, err)
	}
	defer resp.Body.Close()

	return c.decodeResponse(resp, path, result)
}

func (c *Client) put(ctx context.Context, path string, body, result interface{}) error {
	b, err := json.Marshal(body)
	if err != nil {
		return err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPut, c.baseURL+path, bytes.NewReader(b))
	if err != nil {
		return err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-AI-Secret", c.secret)
	resp, err := c.httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("ai-service PUT %s: %w", path, err)
	}
	defer resp.Body.Close()
	return c.decodeResponse(resp, path, result)
}

func (c *Client) get(ctx context.Context, path string, result interface{}) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, c.baseURL+path, nil)
	if err != nil {
		return err
	}
	req.Header.Set("X-AI-Secret", c.secret)

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return fmt.Errorf("ai-service GET %s: %w", path, err)
	}
	defer resp.Body.Close()

	return c.decodeResponse(resp, path, result)
}

func (c *Client) decodeResponse(resp *http.Response, path string, result interface{}) error {
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return err
	}

	if resp.StatusCode >= 400 {
		logger.Error(fmt.Sprintf("ai-service %s -> %d: %s", path, resp.StatusCode, string(body)), nil)
		return fmt.Errorf("ai-service error %d: %s", resp.StatusCode, string(body))
	}

	if result != nil {
		return json.Unmarshal(body, result)
	}
	return nil
}

func getEnvOrDefault(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

// ── Quiz Smart File Import ─────────────────────────────────────────────────────

// ParseQuizFileResponse mirrors ai-service /ai/quiz/parse-file.
type ParseQuizFileResponse struct {
	Questions       []map[string]interface{} `json:"questions"`
	Count           int                      `json:"count"`
	Source          map[string]interface{}   `json:"source"`
	ExtractedImages []map[string]interface{} `json:"extracted_images"`
	Status          string                   `json:"status"`
}

// ParseQuizFile forwards a teacher-uploaded document to the ai-service smart
// import pipeline (PDF scan/text, Word, Excel, PPTX, Markdown, image, text).
func (c *Client) ParseQuizFile(ctx context.Context, filename string, contentType string, fileBytes []byte, pointsPerQuestion int, language string) (*ParseQuizFileResponse, error) {
	ctxWithTimeout, cancel := context.WithTimeout(ctx, 300*time.Second)
	defer cancel()

	var buf bytes.Buffer
	writer := multipart.NewWriter(&buf)
	fw, err := writer.CreateFormFile("file", filename)
	if err != nil {
		return nil, fmt.Errorf("ai.ParseQuizFile: %w", err)
	}
	if _, err := fw.Write(fileBytes); err != nil {
		return nil, fmt.Errorf("ai.ParseQuizFile: %w", err)
	}
	if err := writer.WriteField("points_per_question", fmt.Sprintf("%d", pointsPerQuestion)); err != nil {
		return nil, fmt.Errorf("ai.ParseQuizFile: %w", err)
	}
	if language == "" {
		language = "vi"
	}
	if err := writer.WriteField("language", language); err != nil {
		return nil, fmt.Errorf("ai.ParseQuizFile: %w", err)
	}
	if err := writer.Close(); err != nil {
		return nil, fmt.Errorf("ai.ParseQuizFile: %w", err)
	}

	req, err := http.NewRequestWithContext(ctxWithTimeout, http.MethodPost, c.baseURL+"/ai/quiz/parse-file", &buf)
	if err != nil {
		return nil, fmt.Errorf("ai.ParseQuizFile: %w", err)
	}
	req.Header.Set("Content-Type", writer.FormDataContentType())
	req.Header.Set("X-AI-Secret", c.secret)

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return nil, fmt.Errorf("ai.ParseQuizFile: %w", err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		return nil, fmt.Errorf("ai.ParseQuizFile: %w", err)
	}
	if resp.StatusCode >= 400 {
		logger.Error(fmt.Sprintf("ai-service parse-file -> %d: %s", resp.StatusCode, string(body)), nil)
		return nil, fmt.Errorf("ai-service error %d: %s", resp.StatusCode, string(body))
	}
	var out ParseQuizFileResponse
	if err := json.Unmarshal(body, &out); err != nil {
		return nil, fmt.Errorf("ai.ParseQuizFile: %w", err)
	}
	return &out, nil
}

// ── Bank Auto-Generation ───────────────────────────────────────────────────────

type AuthoringSource struct {
	ContentID    int64  `json:"content_id"`
	SectionID    int64  `json:"section_id"`
	Title        string `json:"title"`
	SectionTitle string `json:"section_title"`
	Type         string `json:"type"`
	Text         string `json:"text"`
}

type GenerateToBankRequest struct {
	CourseID         int64             `json:"course_id"`
	Count            int               `json:"count"`
	BloomLevels      []string          `json:"bloom_levels,omitempty"`
	NodeIDs          []int64           `json:"node_ids,omitempty"`
	Sources          []AuthoringSource `json:"sources,omitempty"`
	Language         string            `json:"language"`
	ExcludeQuestions []string          `json:"exclude_questions"`
}

type GeneratedBankQuestion struct {
	NodeID         *int64                   `json:"node_id"`
	QuestionType   string                   `json:"question_type"`
	QuestionText   string                   `json:"question_text"`
	Points         float64                  `json:"points"`
	BloomLevel     string                   `json:"bloom_level"`
	Difficulty     string                   `json:"difficulty"`
	AnswerOptions  []map[string]interface{} `json:"answer_options"`
	CorrectAnswers []map[string]interface{} `json:"correct_answers"`
	Settings       map[string]interface{}   `json:"settings"`
	Explanation    string                   `json:"explanation"`
	Source         string                   `json:"source"`
	OrderIndex     int                      `json:"order_index"`
}

type GenerateToBankResponse struct {
	Questions     []GeneratedBankQuestion `json:"questions"`
	Count         int                     `json:"count"`
	RejectedCount int                     `json:"rejected_count"`
	Status        string                  `json:"status"`
}

type SuggestBankQuizMetadataRequest struct {
	Questions []string `json:"questions"`
	Language  string   `json:"language"`
}

type SuggestBankQuizMetadataResponse struct {
	Title        string `json:"title"`
	Description  string `json:"description"`
	Instructions string `json:"instructions"`
}

func (c *Client) SuggestBankQuizMetadata(ctx context.Context, questions []string, language string) (*SuggestBankQuizMetadataResponse, error) {
	ctxWithTimeout, cancel := context.WithTimeout(ctx, 60*time.Second)
	defer cancel()
	var resp SuggestBankQuizMetadataResponse
	if err := c.post(ctxWithTimeout, "/ai/quiz/suggest-bank-metadata", SuggestBankQuizMetadataRequest{
		Questions: questions,
		Language:  language,
	}, &resp); err != nil {
		return nil, fmt.Errorf("ai.SuggestBankQuizMetadata: %w", err)
	}
	return &resp, nil
}

// GenerateToBank asks the ai-service to generate classified questions for the
// course bank from LMS-resolved sources. The legacy node route is retained
// only for older callers; the new path fails closed against an old AI version.
func (c *Client) GenerateToBank(ctx context.Context, req GenerateToBankRequest) (*GenerateToBankResponse, error) {
	ctxWithTimeout, cancel := context.WithTimeout(ctx, 420*time.Second)
	defer cancel()
	var resp GenerateToBankResponse
	path := "/ai/quiz/generate-to-bank"
	if req.Sources != nil {
		path = "/ai/quiz/generate-from-sources"
	}
	if err := c.post(ctxWithTimeout, path, req, &resp); err != nil {
		return nil, fmt.Errorf("ai.GenerateToBank: %w", err)
	}
	return &resp, nil
}
