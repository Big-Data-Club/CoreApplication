package handler

import (
	"net/http"
	"strconv"

	"example/hello/internal/dto"
	"example/hello/pkg/logger"
	"github.com/gin-gonic/gin"
)

// CourseSearchScope returns the searchable lessons for the authenticated user's course membership.
func (h *AIHandler) CourseSearchScope(c *gin.Context) {
	courseID, err := strconv.ParseInt(c.Param("courseId"), 10, 64)
	role := c.Query("role")
	if err != nil || courseID <= 0 || (role != "teacher" && role != "student") {
		c.JSON(http.StatusBadRequest, dto.NewErrorResponse("invalid_scope", "Invalid search scope"))
		return
	}
	userID := c.GetInt64("user_id")
	if userID <= 0 {
		c.JSON(http.StatusUnauthorized, dto.NewErrorResponse("unauthorized", "User required"))
		return
	}
	sources, err := h.courseRepo.CourseSearchSources(c.Request.Context(), courseID, userID, role)
	if err != nil {
		logger.Error("Failed to load course search scope", err)
		c.JSON(http.StatusInternalServerError, dto.NewErrorResponse("search_scope", "Course search scope unavailable"))
		return
	}
	if sources == nil {
		c.JSON(http.StatusForbidden, dto.NewErrorResponse("forbidden", "Course unavailable for this role"))
		return
	}
	c.JSON(http.StatusOK, dto.NewDataResponse(sources))
}

func (h *AIHandler) SearchableCourses(c *gin.Context) {
	role := c.Query("role")
	if role != "teacher" && role != "student" {
		c.JSON(http.StatusBadRequest, dto.NewErrorResponse("invalid_scope", "Invalid search role"))
		return
	}
	userID := c.GetInt64("user_id")
	if userID <= 0 {
		c.JSON(http.StatusUnauthorized, dto.NewErrorResponse("unauthorized", "User required"))
		return
	}
	courses, err := h.courseRepo.SearchableCourses(c.Request.Context(), userID, role)
	if err != nil {
		logger.Error("Failed to list searchable courses", err)
		c.JSON(http.StatusInternalServerError, dto.NewErrorResponse("search_scope", "Course list unavailable"))
		return
	}
	c.JSON(http.StatusOK, dto.NewDataResponse(courses))
}
