package handler

import (
	"context"
	"net/http"
	"net/url"
	"strconv"
	"time"

	"example/hello/internal/dto"
	"github.com/gin-gonic/gin"
)

// InspectCourseIndex is restricted to course owners/admins; no file URLs or keys are returned.
func (h *AIHandler) InspectCourseIndex(c *gin.Context) {
	courseID, err := strconv.ParseInt(c.Param("courseId"), 10, 64)
	if err != nil || courseID <= 0 {
		c.JSON(400, dto.NewErrorResponse("bad_request", "Invalid course"))
		return
	}
	if err := h.assertCourseOwner(c, courseID); err != nil {
		return
	}
	query := url.Values{}
	for _, key := range []string{"content_id", "modality", "offset", "limit"} {
		if value := c.Query(key); value != "" {
			query.Set(key, value)
		}
	}
	ctx, cancel := context.WithTimeout(c.Request.Context(), 15*time.Second)
	defer cancel()
	result, err := h.aiClient.InspectCourseIndex(ctx, courseID, query.Encode())
	if err != nil {
		c.JSON(http.StatusBadGateway, dto.NewErrorResponse("ai_error", "Index inspection unavailable"))
		return
	}
	c.JSON(http.StatusOK, dto.NewDataResponse(result))
}
