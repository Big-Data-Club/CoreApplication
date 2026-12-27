package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"example/hello/internal/config"
	"example/hello/internal/handler"
	"example/hello/internal/middleware"
	"example/hello/internal/repository"
	"example/hello/internal/service"
	"example/hello/pkg/ai"
	"example/hello/pkg/cache"
	"example/hello/pkg/database"
	"example/hello/pkg/kafka"
	"example/hello/pkg/logger"
	"example/hello/pkg/storage"

	"github.com/gin-gonic/gin"
	"github.com/lib/pq"
	swaggerFiles "github.com/swaggo/files"
	ginSwagger "github.com/swaggo/gin-swagger"

	// Import generated swagger docs
	_ "example/hello/docs"
)

// @title LMS API Documentation
// @version 1.0
// @description This is the API documentation for LMS (Learning Management System)
// @termsOfService https://bdc.hpcc.vn/terms

// @contact.name API Support
// @contact.url https://bdc.hpcc.vn/support
// @contact.email support@bdc.hpcc.vn

// @license.name Apache 2.0
// @license.url http://www.apache.org/licenses/LICENSE-2.0.html

// @host localhost:3000
// @BasePath /lmsapiv1

// @securityDefinitions.apikey BearerAuth
// @in header
// @name Authorization
// @description Type "Bearer" followed by a space and JWT token.

func main() {
	// Load configuration
	cfg, err := config.Load()
	if err != nil {
		log.Fatal("Failed to load config:", err)
	}

	// Initialize logger
	logger.Init(cfg.App.Env)

	// Initialize database
	db, err := database.NewPostgresDB(cfg.Database)
	if err != nil {
		logger.Fatal("Failed to connect to database", err)
	}
	defer db.Close()
	migrationCtx, migrationCancel := context.WithTimeout(context.Background(), 30*time.Second)
	err = database.EnsureFarmLearningSchema(migrationCtx, db)
	migrationCancel()
	if err != nil {
		logger.Fatal("Failed to initialize farm learning schema", err)
	}

	noticeSchemaCtx, cancelNoticeSchema := context.WithTimeout(context.Background(), 30*time.Second)
	if err := database.EnsureLearningNotificationSchema(noticeSchemaCtx, db); err != nil {
		cancelNoticeSchema()
		logger.Fatal("Failed to initialize learning notification schema", err)
	}
	cancelNoticeSchema()

	assessmentCtx, cancelAssessment := context.WithTimeout(context.Background(), 30*time.Second)
	if err := database.EnsureQuizAssessmentSchema(assessmentCtx, db); err != nil {
		cancelAssessment()
		logger.Fatal("Apply LMS V024 quiz assessment migration before starting this image", err)
	}
	cancelAssessment()

	safetyCtx, cancelSafety := context.WithTimeout(context.Background(), 5*time.Second)
	var safetyReady bool
	err = db.QueryRowContext(safetyCtx, `SELECT to_regclass('lms_file_assets') IS NOT NULL AND to_regclass('lms_quiz_effects') IS NOT NULL AND to_regclass('lms_processed_interactions') IS NOT NULL AND to_regclass('lms_callback_receipts') IS NOT NULL`).Scan(&safetyReady)
	cancelSafety()
	if err != nil || !safetyReady {
		logger.Fatal("Apply LMS migration V022 before starting this image", err)
	}

	// Initialize Redis cache
	redisClient, err := cache.NewRedisClient(cfg.Redis)
	if err != nil {
		logger.Fatal("Failed to connect to Redis", err)
	}
	defer redisClient.Close()

	// Initialize storage
	storageCfg := config.LoadStorageConfig()
	var storageProvider storage.Storage

	if storageCfg.Type == "minio" {
		storageProvider, err = storage.NewMinIOStorage(storageCfg)
		if err != nil {
			logger.Fatal("Failed to initialize MinIO storage", err)
		}
		logger.Info("Using MinIO storage")
	} else {
		storageProvider, err = storage.NewLocalStorage(storageCfg.LocalBasePath)
		if err != nil {
			logger.Fatal("Failed to initialize local storage", err)
		}
		logger.Info("Using local storage")
	}

	aiClient := ai.NewClient()

	workerCtx, stopWorkers := context.WithCancel(context.Background())
	defer stopWorkers()
	var workers sync.WaitGroup
	startWorker := func(fn func(context.Context)) { workers.Add(1); go func() { defer workers.Done(); fn(workerCtx) }() }
	// Initialize repositories
	userRepo := repository.NewUserRepository(db)
	courseRepo := repository.NewCourseRepository(db)
	enrollmentRepo := repository.NewEnrollmentRepository(db)
	quizRepo := repository.NewQuizRepository(db)
	forumRepo := repository.NewForumRepository(db)
	progressRepo := repository.NewProgressRepository(db)
	analyticsRepo := repository.NewAnalyticsRepository(db)
	roleDefRepo := repository.NewRoleDefinitionRepository(db)
	permRepo := repository.NewPermissionRepository(db)
	orgRepo := repository.NewOrganizationRepository(db)

	flashcardRepo := repository.NewFlashcardRepository(db)
	microLessonRepo := repository.NewMicroLessonRepository(db)
	microInteractionRepo := repository.NewMicroInteractionRepository(db)
	microQuizRepo := repository.NewMicroQuizRepository(db)
	sectionOverviewRepo := repository.NewSectionOverviewRepository(db)
	learningEventRepo := repository.NewLearningEventRepository(db)

	kafka.InitProducer()
	defer kafka.CloseProducer()

	startWorker(func(ctx context.Context) {
		kafka.StartConsumer(ctx, func(ctx context.Context, event kafka.ProcessDocumentStatusEvent) error {
			logger.Info(fmt.Sprintf("Received status update for content %d: %s", event.ContentID, event.Status))
			if event.Status == "completed" || event.Status == "success" {
				event.Status = "indexed"
			}
			return courseRepo.UpdateContentAIIndexStatus(ctx, event.ContentID, event.Status)
		})
	})

	startWorker(func(ctx context.Context) {
		kafka.StartAIJobStatusConsumer(ctx, func(ctx context.Context, event kafka.AIJobStatusEvent) error {
			logger.Info(fmt.Sprintf("Received AI job status for %s: %s", event.JobID, event.Status))

			// Enrich suggested documents if completed
			if event.Status == "completed" && event.Result != nil {
				if resultFields, ok := event.Result.(map[string]interface{}); ok {
					if docs, ok := resultFields["suggested_documents"].([]interface{}); ok {
						for _, docItem := range docs {
							if docMap, ok := docItem.(map[string]interface{}); ok {
								var contentID int64
								if cidVal, ok := docMap["content_id"]; ok {
									switch v := cidVal.(type) {
									case float64:
										contentID = int64(v)
									case int64:
										contentID = v
									case int:
										contentID = int64(v)
									}
								}

								if contentID > 0 {
									content, err := courseRepo.GetContentByID(ctx, contentID)
									if err == nil && content != nil {
										docMap["title"] = content.Title
										if content.FilePath.Valid && content.FilePath.String != "" {
											docMap["file_url"] = fmt.Sprintf("/files/%s", content.FilePath.String)
										}
									}
								}
							}
						}
					}
				}
			}

			// Serialize and store into Redis
			data, _ := json.Marshal(event)
			redisKey := "ai_job:" + event.JobID
			if err := redisClient.Set(ctx, redisKey, data, 24*time.Hour); err != nil {
				return err
			}
			if err := redisClient.Publish(ctx, "ai_job_events:"+event.JobID, string(data)); err != nil {
				// The saved Redis value keeps polling/status recovery possible; a
				// transient Pub/Sub failure must not fail the Kafka consumer offset.
				logger.Warn(fmt.Sprintf("Failed to publish live AI job event %s: %v", event.JobID, err))
			}
			return nil
		})
	})

	// "Compact Graph" cascade: when AI merges nodes, repoint our own node_id columns.
	startWorker(func(ctx context.Context) {
		kafka.StartNodeMergedConsumer(ctx, func(ctx context.Context, event kafka.NodeMergedEvent) error {
			if len(event.AbsorbedIDs) == 0 {
				return nil
			}
			logger.Info(fmt.Sprintf(
				"Cascading node merge: survivor=%d absorbed=%d",
				event.SurvivorID, len(event.AbsorbedIDs)))

			absorbed := pq.Array(event.AbsorbedIDs)
			if _, err := db.ExecContext(ctx,
				`UPDATE micro_lessons SET node_id = $1 WHERE node_id = ANY($2)`,
				event.SurvivorID, absorbed); err != nil {
				return fmt.Errorf("micro_lessons cascade: %w", err)
			}
			if _, err := db.ExecContext(ctx,
				`UPDATE micro_quizzes SET node_id = $1 WHERE node_id = ANY($2)`,
				event.SurvivorID, absorbed); err != nil {
				return fmt.Errorf("micro_quizzes cascade: %w", err)
			}
			if _, err := db.ExecContext(ctx,
				`UPDATE quiz_questions SET node_id = $1 WHERE node_id = ANY($2)`,
				event.SurvivorID, absorbed); err != nil {
				return fmt.Errorf("quiz_questions cascade: %w", err)
			}
			return nil
		})
	})

	// Initialize services. Services that benefit from caching (read-heavy CRUD
	// paths) receive the shared *cache.RedisCache; each service builds its own
	// singleflight-backed Loader internally so cache stampedes on hot keys
	// only ever produce one DB query per process.
	userService := service.NewUserService(userRepo, redisClient)
	orgService := service.NewOrganizationService(orgRepo, userRepo, redisClient)
	fileAccess := service.NewFileAccessService(repository.NewFileRepository(db, cfg.Upload.MaxUserStorageBytes))
	courseService := service.NewCourseService(courseRepo, userRepo, enrollmentRepo, orgRepo, redisClient, aiClient, fileAccess)
	enrollmentService := service.NewEnrollmentService(enrollmentRepo, courseRepo, userRepo, progressRepo, orgRepo, redisClient)
	bankRepo := repository.NewQuestionBankRepository(db)
	quizService := service.NewQuizService(quizRepo, courseRepo, userRepo, progressRepo, aiClient, bankRepo)
	bankService := service.NewQuestionBankService(bankRepo, quizRepo, courseRepo, aiClient)
	for i := 0; i < cfg.Limits.EffectWorkers; i++ {
		startWorker(quizService.RunEffects)
	}

	userSyncService := service.NewUserSyncService(userRepo, redisClient)
	forumService := service.NewForumService(forumRepo, courseRepo)
	syncSecret := os.Getenv("LMS_SYNC_SECRET")
	progressService := service.NewProgressService(progressRepo, enrollmentRepo, redisClient)
	analyticsService := service.NewAnalyticsService(analyticsRepo, courseRepo, enrollmentRepo, aiClient, redisClient)
	flashcardService := service.NewFlashcardService(flashcardRepo, aiClient, redisClient)
	microInteractionService := service.NewMicroInteractionService(microInteractionRepo, microLessonRepo)
	roleAdminService := service.NewRoleAdminService(roleDefRepo, userRepo, redisClient)
	permService := service.NewPermissionService(permRepo, redisClient)
	learningEventService := service.NewLearningEventService(learningEventRepo, service.NewKafkaService())

	// Heatmap analytics worker: consumes Quick Action Panel interactions
	// off `lms.analytics.interactions` and updates knowledge_node_mastery.
	startWorker(func(ctx context.Context) {
		kafka.StartMicroInteractionConsumer(ctx, func(ctx context.Context, ev kafka.MicroInteractionEvent) error {
			return microInteractionService.ApplyEvent(ctx, ev)
		})
	})

	// Initialize handlers.
	notificationService := service.NewNotificationService(db, redisClient)
	notificationHandler := handler.NewNotificationHandler(notificationService, redisClient)
	startWorker(notificationService.Run)
	startWorker(func(ctx context.Context) {
		kafka.StartNotificationHintConsumer(ctx, func(ctx context.Context, userID int64) error {
			hintCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
			defer cancel()
			return redisClient.Publish(hintCtx, fmt.Sprintf("learning:user:%d", userID), "refresh")
		})
	})
	userHandler := handler.NewUserHandler(userService)
	courseHandler := handler.NewCourseHandler(courseService)
	coTeacherHandler := handler.NewCoTeacherHandler(courseService)
	enrollmentHandler := handler.NewEnrollmentHandler(enrollmentService)
	fileHandler := handler.NewFileHandler(storageProvider, cfg.Upload, fileAccess)
	syncHandler := handler.NewUserSyncHandler(userSyncService, syncSecret)
	quizHandler := handler.NewQuizHandler(quizService, storageProvider)
	questionBankHandler := handler.NewQuestionBankHandler(bankService)
	forumHandler := handler.NewForumHandler(forumService)
	progressHandler := handler.NewProgressHandler(progressService)
	analyticsHandler := handler.NewAnalyticsHandler(analyticsService, aiClient)
	aiHandler := handler.NewAIHandler(aiClient, courseRepo, quizRepo, redisClient)
	flashcardHandler := handler.NewFlashcardHandler(flashcardService, enrollmentService)
	microLessonHandler := handler.NewMicroLessonHandler(microLessonRepo, courseRepo, aiClient, redisClient)
	microQuizHandler := handler.NewMicroQuizHandler(microQuizRepo, courseRepo, quizRepo, aiClient, redisClient)
	microInteractionHandler := handler.NewMicroInteractionHandler(microInteractionService)
	farmLearningHandler := handler.NewFarmLearningHandler(service.NewFarmLearningService(db, flashcardService, microInteractionRepo), cfg.AIConf.Secret)
	sectionOverviewHandler := handler.NewSectionOverviewHandler(sectionOverviewRepo, courseRepo, quizRepo, aiClient, redisClient)
	roleAdminHandler := handler.NewRoleAdminHandler(roleAdminService)
	permHandler := handler.NewPermissionHandler(permService)
	orgHandler := handler.NewOrganizationHandler(orgService)
	courseBlueprintHandler := handler.NewCourseBlueprintHandler(aiClient, orgRepo, courseService)
	competencyAIHandler := handler.NewCompetencyAIHandler(aiClient)
	personalizedLearningHandler := handler.NewPersonalizedLearningHandler(learningEventService, courseService)

	// Setup Gin router
	if cfg.App.Env == "production" {
		gin.SetMode(gin.ReleaseMode)
	}

	router := gin.New()
	// Only explicitly configured proxies may supply client-IP forwarding headers.
	if err := router.SetTrustedProxies(cfg.Server.TrustedProxies); err != nil {
		logger.Fatal("Invalid trusted proxy configuration", err)
	}

	router.MaxMultipartMemory = 64 << 20 // 64 MB
	router.Use(gin.Recovery())
	router.Use(middleware.RequestID())
	router.Use(middleware.Logger())
	router.Use(middleware.CORS(cfg.CORS))
	router.Use(middleware.RateLimit(redisClient, cfg.Limits.IPPerMinute))
	router.Use(middleware.RequestBudget(cfg.Upload.MaxSize, cfg.Limits))

	// Health check
	healthHandler := func(c *gin.Context) {
		c.JSON(http.StatusOK, gin.H{
			"status":  "healthy",
			"time":    time.Now(),
			"version": cfg.App.Version,
		})
	}
	router.GET("/health", healthHandler)
	router.HEAD("/health", healthHandler)
	router.GET("/ready", func(c *gin.Context) {
		ctx, cancel := context.WithTimeout(c.Request.Context(), time.Second)
		defer cancel()
		if db.PingContext(ctx) != nil || redisClient.HealthCheck(ctx) != nil {
			c.Status(http.StatusServiceUnavailable)
			return
		}
		c.Status(http.StatusOK)
	})

	// Swagger documentation with dynamic URL configuration
	// Development: http://localhost:3000/lmsapidocs/swagger/index.html
	// Production: https://bdc.hpcc.vn/lmsapidocs/swagger/index.html
	swaggerURL := "/lmsapidocs/swagger/doc.json"

	router.GET("/swagger/*any", ginSwagger.WrapHandler(swaggerFiles.Handler,
		ginSwagger.URL(swaggerURL),
		ginSwagger.DefaultModelsExpandDepth(-1),
		ginSwagger.PersistAuthorization(true),
	))

	// API v1 routes
	v1 := router.Group("/api/v1")
	v1.Use(middleware.NoCache())
	{
		farmLearning := v1.Group("/internal/farm")
		farmLearning.Use(farmLearningHandler.Authenticate)
		farmLearning.GET("/question", farmLearningHandler.Question)
		farmLearning.POST("/attempt", farmLearningHandler.Attempt)
		// SYNC ROUTES
		sync := v1.Group("/sync")
		sync.Use(syncHandler.SyncSecret())
		{
			sync.POST("/user", syncHandler.SyncUser)
			sync.POST("/users/bulk", syncHandler.BulkSyncUsers)
			sync.DELETE("/user/:userId", syncHandler.DeleteUser)
			sync.POST("/organizations", syncHandler.SyncOrganization)
			sync.DELETE("/organizations/:orgId", syncHandler.DeleteOrganization)
			sync.POST("/organization-members", syncHandler.SyncOrganizationMember)
			sync.DELETE("/organization-members/:orgId/users/:userId", syncHandler.RemoveOrganizationMember)
		}

		// FILE SERVING - Public access (no auth needed for viewing)
		files := v1.Group("/files")
		files.Use(middleware.OptionalIdentity(cfg.JWT.Secret, cfg.AIConf.Secret))
		files.Use(middleware.LoadLocalRoles(userRepo, redisClient))
		files.Use(middleware.RateLimitByUser(redisClient, cfg.Limits.UserPerMinute, cfg.Limits.CostlyPerMinute, time.Minute))
		{
			// Public file serving endpoint
			files.GET("/serve/*filepath", fileHandler.ServeFile)
			files.HEAD("/serve/*filepath", fileHandler.ServeFile)
			files.GET("/download/*filepath", fileHandler.DownloadFile)
			files.HEAD("/download/*filepath", fileHandler.DownloadFile)

			// Protected endpoints - require authentication
			// 1. Flexible endpoints (Internal Service Secret OR JWT)
			flexible := files.Group("")
			flexible.Use(middleware.RequireIdentity(true))

			{
				flexible.GET("/presigned/*filepath", fileHandler.GetPresignedURL)
			}

			// 2. Strict protected endpoints (JWT ONLY)
			protected := files.Group("")
			protected.Use(middleware.RequireIdentity(false))

			{
				protected.POST("/upload", fileHandler.UploadFile)
				protected.DELETE("/delete/*filepath", fileHandler.DeleteFile)
			}
		}

		// -- Section management (Internal Service Secret OR JWT) --------------
		// AI service calls these endpoints using X-API-Secret header.
		// Normal users continue to use JWT authentication.
		flexCourses := v1.Group("/courses")
		flexCourses.Use(middleware.ServiceOrAuthMiddleware(cfg.JWT.Secret, cfg.AIConf.Secret))
		flexCourses.Use(middleware.LoadLocalRoles(userRepo, redisClient))
		flexCourses.Use(middleware.RateLimitByUser(redisClient, cfg.Limits.UserPerMinute, cfg.Limits.CostlyPerMinute, time.Minute))
		{
			// MCP creates the private course draft before it can create its
			// sections and lessons. Keep this on the service-or-JWT boundary so
			// the AI service's X-API-Secret is accepted for that first request.
			flexCourses.POST("", courseHandler.CreateCourse)
			flexCourses.POST("/:courseId/sections", courseHandler.CreateSection)
			flexCourses.GET("/:courseId/sections", courseHandler.ListSections)
			flexCourses.POST("/:courseId/authoring-context", courseHandler.AuthoringSources)
			flexCourses.GET("/:courseId/search-scope", aiHandler.CourseSearchScope)
			flexCourses.GET("/searchable", aiHandler.SearchableCourses)
			flexCourses.GET("/my", courseHandler.ListMyCourses)
			// MCP writes are authorized by its own course-owner gate and call
			// through the AI service using X-API-Secret. Keep their LMS routes
			// on the same service-or-JWT boundary as sections.
			flexCourses.POST("/:courseId/question-bank", questionBankHandler.CreateItems)
			flexCourses.GET("/:courseId/question-bank", questionBankHandler.ListItems)
			flexCourses.GET("/:courseId/question-bank/stats", questionBankHandler.Stats)
			flexCourses.POST("/:courseId/question-bank/generate", questionBankHandler.GenerateToBank)
			flexCourses.POST("/:courseId/question-bank/create-quiz", questionBankHandler.CreateQuizFromBank)
			flexCourses.POST("/:courseId/question-bank/suggest-quiz", questionBankHandler.SuggestQuizMetadata)
		}
		flexSections := v1.Group("/sections")
		flexSections.Use(middleware.ServiceOrAuthMiddleware(cfg.JWT.Secret, cfg.AIConf.Secret))
		flexSections.Use(middleware.LoadLocalRoles(userRepo, redisClient))
		flexSections.Use(middleware.RateLimitByUser(redisClient, cfg.Limits.UserPerMinute, cfg.Limits.CostlyPerMinute, time.Minute))
		{
			flexSections.GET("/:sectionId", courseHandler.GetSection)
			flexSections.PUT("/:sectionId", courseHandler.UpdateSection)
			flexSections.DELETE("/:sectionId", courseHandler.DeleteSection)
			flexSections.POST("/:sectionId/content", courseHandler.CreateContent)
			flexSections.GET("/:sectionId/content", courseHandler.ListContent)
			flexSections.PUT("/:sectionId/content/reorder", courseHandler.ReorderContents)
		}
		// Content mutations made by the internal AI/MCP service must use the
		// same service-secret boundary as content creation.  The MCP adapter
		// verifies course ownership before it reaches this route; normal browser
		// traffic still uses JWT through the auth group below.
		flexContent := v1.Group("/content")
		flexContent.Use(middleware.ServiceOrAuthMiddleware(cfg.JWT.Secret, cfg.AIConf.Secret))
		flexContent.Use(middleware.LoadLocalRoles(userRepo, redisClient))
		flexContent.Use(middleware.RateLimitByUser(redisClient, cfg.Limits.UserPerMinute, cfg.Limits.CostlyPerMinute, time.Minute))
		{
			flexContent.PUT("/:contentId", courseHandler.UpdateContent)
		}

		// Protected routes - require authentication
		auth := v1.Group("")
		auth.Use(middleware.AuthMiddleware(cfg.JWT.Secret))
		auth.Use(middleware.RateLimitByUser(redisClient, cfg.Limits.UserPerMinute, cfg.Limits.CostlyPerMinute, time.Minute))
		auth.Use(middleware.LimitStreamsPerUser(cfg.Limits.StreamsPerUser))
		auth.GET("/notifications", notificationHandler.List)
		auth.POST("/notifications/read", notificationHandler.Read)
		auth.GET("/notifications/stream", notificationHandler.Stream)
		auth.Use(middleware.LoadLocalRoles(userRepo, redisClient))
		{
			// User role management
			auth.GET("/me/roles", userHandler.GetMyRoles)
			auth.GET("/users/teachers", userHandler.SearchTeachers)

			// Admin role management
			adminRoles := auth.Group("/admin/roles")
			adminRoles.Use(middleware.RequirePermission(permService, "ROLE_MANAGE"))
			{
				adminRoles.GET("", roleAdminHandler.ListRoles)
				adminRoles.POST("", roleAdminHandler.CreateRole)
				adminRoles.PUT("/:id", roleAdminHandler.UpdateRole)
				adminRoles.DELETE("/:id", roleAdminHandler.DeleteRole)
				// Permission management per role
				adminRoles.GET("/:id/permissions", permHandler.GetRolePermissions)
				adminRoles.PUT("/:id/permissions", permHandler.AssignPermissions)
			}
			adminPerms := auth.Group("/admin/permissions")
			adminPerms.Use(middleware.RequirePermission(permService, "ROLE_MANAGE"))
			{
				adminPerms.GET("", permHandler.ListPermissions)
			}
			adminUsers := auth.Group("/admin/users")
			adminUsers.Use(middleware.RequirePermission(permService, "ROLE_MANAGE"))
			{
				adminUsers.GET("/:userId/roles", roleAdminHandler.GetUserRoles)
				adminUsers.PUT("/:userId/roles", roleAdminHandler.AssignRoleToUser)
				adminUsers.DELETE("/:userId/roles/:role", roleAdminHandler.RemoveRoleFromUser)
			}

			// ORGANIZATION MANAGEMENT (Super Admin)
			adminOrgs := auth.Group("/admin/organizations")
			adminOrgs.Use(middleware.RequireRoles("ADMIN"))
			{
				adminOrgs.GET("", orgHandler.ListOrganizations)
				adminOrgs.POST("", orgHandler.CreateOrganization)
				adminOrgs.GET("/:id", orgHandler.GetOrganization)
				adminOrgs.PUT("/:id", orgHandler.UpdateOrganization)
				adminOrgs.DELETE("/:id", orgHandler.DeactivateOrganization)
				adminOrgs.GET("/:id/stats", orgHandler.GetOrgStats)
				adminOrgs.GET("/:id/members", orgHandler.ListMembers)
				adminOrgs.POST("/:id/members", orgHandler.AddMember)
				adminOrgs.POST("/:id/members/bulk", orgHandler.BulkAddMembers)
				adminOrgs.PUT("/:id/members/:userId/role", orgHandler.UpdateMemberRole)
				adminOrgs.DELETE("/:id/members/:userId", orgHandler.RemoveMember)
			}
			adminCourses := auth.Group("/admin/courses")
			adminCourses.Use(middleware.RequireRoles("ADMIN"))
			{
				adminCourses.GET("", courseHandler.ListAllCoursesForAdmin)
			}

			// Student-facing: list my orgs
			auth.GET("/my/orgs", orgHandler.GetMyOrganizations)

			// -- Composite Analytics (Quick Action Panel + heatmap) ---------
			// POST /analytics/micro-interaction is hit by every flashcard
			// flip, quick-check answer, "Ask AI" message and lesson
			// completion. The endpoint persists a raw row + publishes a
			// Kafka event; the consumer-side worker maintains the
			// composite mastery scores read by GET /analytics/heatmap.
			analytics := auth.Group("/analytics")
			{
				analytics.POST("/micro-interaction", microInteractionHandler.RecordInteraction)
				analytics.GET("/heatmap",
					middleware.RequirePermission(permService, "ANALYTICS_VIEW"),
					microInteractionHandler.GetHeatmap)
				analytics.GET("/heatmap/me", microInteractionHandler.GetStudentHeatmap)
				analytics.GET("/teacher-dashboard", analyticsHandler.GetTeacherDashboardSummary)
			}

			// COURSE MANAGEMENT
			auth.POST("/course-blueprints", courseBlueprintHandler.Create)
			auth.GET("/course-blueprints/:blueprintId", courseBlueprintHandler.Get)
			auth.PUT("/course-blueprints/:blueprintId", courseBlueprintHandler.Update)
			auth.POST("/course-blueprints/:blueprintId/approve", courseBlueprintHandler.Approve)
			auth.POST("/course-blueprints/:blueprintId/apply", courseBlueprintHandler.Apply)
			auth.POST("/course-blueprints/:blueprintId/cancel", courseBlueprintHandler.Cancel)
			courses := auth.Group("/courses")
			{
				courses.POST("/:courseId/material-routing", courseBlueprintHandler.CreateMaterialRouting)
				courses.GET("/:courseId/material-routing/:routingId", courseBlueprintHandler.GetMaterialRouting)
				courses.POST("/:courseId/material-routing/apply", courseBlueprintHandler.ApplyMaterialRouting)
				// Public course routes (anyone authenticated can view published courses)
				courses.GET("", courseHandler.ListPublishedCourses)
				courses.GET("/categories", courseHandler.GetCategories)
				courses.GET("/:courseId", courseHandler.GetCourse)

				// Teacher/Admin only - Update/Delete/Publish course
				courses.PUT("/:courseId", courseHandler.UpdateCourse)
				courses.PUT("/:courseId/sections/reorder", courseHandler.ReorderSections)
				// Ownership is checked by CourseService, allowing a teacher to delete
				// only their own course without granting system-wide delete permission.
				courses.DELETE("/:courseId", courseHandler.DeleteCourse)
				courses.POST("/:courseId/archive", courseHandler.ArchiveCourse)
				courses.POST("/:courseId/unarchive", courseHandler.UnarchiveCourse)
				courses.POST("/:courseId/publish", courseHandler.PublishCourse)

				// Co-teachers management
				courses.POST("/:courseId/co-teachers", coTeacherHandler.AddCoTeacher)
				courses.DELETE("/:courseId/co-teachers/:userId", coTeacherHandler.RemoveCoTeacher)
				courses.GET("/:courseId/co-teachers", coTeacherHandler.ListCoTeachers)

				// -- Analytics (Teacher / Admin only)
				courses.GET("/:courseId/quiz-analytics", analyticsHandler.GetCourseQuizAnalytics)
				courses.GET("/:courseId/student-progress-overview", analyticsHandler.GetStudentProgressOverview)

				// Course learners management
				courses.GET("/:courseId/learners", enrollmentHandler.GetCourseLearners)
				courses.POST("/:courseId/bulk-enroll", enrollmentHandler.BulkEnroll)

				// -- Analytics (Student) -----------------------------------
				courses.GET("/:courseId/my-quiz-scores", analyticsHandler.GetMyQuizScores)
				courses.GET("/:courseId/analytics/weaknesses", analyticsHandler.GetStudentWeaknesses)
				courses.GET("/:courseId/analytics/flashcard-stats", analyticsHandler.GetFlashcardStats)
				courses.GET("/:courseId/analytics/student-summary", analyticsHandler.GetStudentAnalyticsSummary)

				// -- Flashcards (Student) ----------------------------------
				courses.GET("/:courseId/flashcards/due", flashcardHandler.ListDueFlashcards)
				courses.GET("/:courseId/nodes/:nodeId/flashcards", flashcardHandler.ListFlashcards)
				courses.GET("/:courseId/flashcards", flashcardHandler.ListFlashcards)

				// -- Progress tracking (Student) ---------------------------
				courses.GET("/:courseId/my-progress", progressHandler.GetMyProgress)
				courses.GET("/:courseId/progress-detail", progressHandler.GetMyProgressDetail)
			}

			// Personal course library and legacy flashcard review
			auth.POST("/courses/:courseId/flashcard-library", handler.NewPersonalFlashcardHandler(aiClient, enrollmentService, service.NewStudySourceService(courseRepo, microLessonRepo)).Action)
			flashcards := auth.Group("/flashcards")
			{
				flashcards.POST("/:flashcardId/review", flashcardHandler.ReviewFlashcard)
			}

			// CONTENT MANAGEMENT
			content := auth.Group("/content")
			{
				content.GET("/:contentId", courseHandler.GetContent)
				content.GET("/:contentId/quiz", quizHandler.GetQuizByContentID)
				content.DELETE("/:contentId", courseHandler.DeleteContent)
				// -- Progress tracking (Student) ---------------------------
				content.POST("/:contentId/complete", progressHandler.MarkComplete)
				content.POST("/:contentId/process", aiHandler.TriggerDocumentProcess)

				content.POST("/:contentId/ai-index", aiHandler.TriggerContentAutoIndex)
				content.GET("/:contentId/ai-index-status", aiHandler.GetContentAutoIndexStatus)
				content.POST("/batch-ai-index-status", aiHandler.BatchGetContentAutoIndexStatus)
			}

			// ENROLLMENT MANAGEMENT (Internal Service Secret OR JWT)
			enrollments := v1.Group("/enrollments")
			enrollments.Use(middleware.ServiceOrAuthMiddleware(cfg.JWT.Secret, cfg.AIConf.Secret))
			enrollments.Use(middleware.LoadLocalRoles(userRepo, redisClient))
			{
				// Student enrollment
				enrollments.POST("", enrollmentHandler.EnrollCourse)
				enrollments.GET("/my", enrollmentHandler.GetMyEnrollments)
				enrollments.DELETE("/:enrollmentId", enrollmentHandler.CancelEnrollment)

				// Teacher approval/rejection
				enrollments.PUT("/:enrollmentId/accept", enrollmentHandler.AcceptEnrollment)
				enrollments.PUT("/:enrollmentId/reject", enrollmentHandler.RejectEnrollment)
			}

			quizzes := auth.Group("/quizzes")
			{
				// Teacher/Admin - Quiz CRUD
				quizzes.POST("", quizHandler.CreateQuiz)
				quizzes.GET("/:quizId", quizHandler.GetQuiz)
				quizzes.PUT("/:quizId", quizHandler.UpdateQuiz)
				quizzes.DELETE("/:quizId", quizHandler.DeleteQuiz)
				// NOTE: quiz assembly from the question bank lives at
				// POST /courses/:courseId/question-bank/create-quiz - a literal
				// sibling of /:quizId here would make gin's router panic.

				// Question Management
				quizzes.POST("/:quizId/questions", quizHandler.CreateQuestion)
				quizzes.POST("/:quizId/questions/batch", quizHandler.BatchCreateQuestions)
				quizzes.GET("/:quizId/questions", quizHandler.ListQuestions)

				// Student - Take Quiz
				quizzes.POST("/:quizId/start", quizHandler.StartQuizAttempt)
				quizzes.GET("/:quizId/my-attempts", quizHandler.GetMyQuizAttempts)
				quizzes.GET("/:quizId/focus-report", quizHandler.GetFocusReport)
				quizResultsHandler := handler.NewQuizResultsHandler(quizService, redisClient)
				quizIndexHandler := handler.NewQuizIndexHandler(quizService)
				quizzes.POST("/:quizId/index", quizIndexHandler.Action("queue"))
				quizzes.GET("/:quizId/index", quizIndexHandler.Action("state"))
				quizzes.POST("/:quizId/index/search", quizIndexHandler.Action("search"))
				quizzes.POST("/:quizId/index/suggest", quizIndexHandler.Action("suggest"))
				quizzes.POST("/:quizId/index/link", quizIndexHandler.Action("link"))
				quizzes.GET("/:quizId/results", quizResultsHandler.Get)
				quizzes.GET("/:quizId/results/attempts/:attemptId", quizResultsHandler.Answers)
				quizzes.POST("/:quizId/results/insights", quizResultsHandler.Analyze)
				quizzes.GET("/:quizId/results/insights/:jobId", quizResultsHandler.Status)

				// Grading
				quizzes.GET("/:quizId/grading", quizHandler.ListAnswersForGrading)
				quizzes.POST("/:quizId/bulk-grade", quizHandler.BulkGrade)
				quizzes.GET("/:quizId/all-attempts", analyticsHandler.GetQuizAllAttempts)
				quizzes.GET("/:quizId/wrong-answer-stats", analyticsHandler.GetQuizWrongAnswerStats)
			}

			// QUESTION ROUTES
			questions := auth.Group("/questions")
			{
				questions.PUT("/:questionId", quizHandler.UpdateQuestion)
				questions.DELETE("/:questionId", quizHandler.DeleteQuestion)

				questions.POST("/:questionId/images", quizHandler.UploadQuestionImage)
				questions.GET("/:questionId/images", quizHandler.ListQuestionImages)
				questions.DELETE("/:questionId/images/:imageId", quizHandler.DeleteQuestionImage)
			}

			// QUESTION BANK ITEM ROUTES (single-item ops)
			questionBank := auth.Group("/question-bank")
			{
				questionBank.PATCH("/:itemId", questionBankHandler.UpdateItem)
				questionBank.DELETE("/:itemId", questionBankHandler.DeleteItem)
			}

			// QUIZ ATTEMPT ROUTES
			attempts := auth.Group("/attempts")
			{
				attempts.GET("/:attemptId/answers", quizHandler.GetAttemptAnswers)
				attempts.POST("/:attemptId/answers", quizHandler.SubmitAnswer)
				attempts.POST("/:attemptId/submit", quizHandler.SubmitQuiz)
				attempts.GET("/:attemptId/result", quizHandler.GetQuizResult)
				attempts.GET("/:attemptId/review", quizHandler.ReviewQuiz)
				attempts.GET("/:attemptId/summary", quizHandler.GetAttemptSummary)
			}

			// ANSWER GRADING ROUTES
			answers := auth.Group("/answers")
			{
				answers.POST("/:answerId/grade", quizHandler.GradeAnswer)
			}

			// FORUM ROUTES
			// Forum posts on content
			content.POST("/:contentId/forum/posts", forumHandler.CreatePost)
			content.GET("/:contentId/forum/posts", forumHandler.ListPosts)

			// Individual forum posts
			forum := auth.Group("/forum")
			{
				// Post operations
				posts := forum.Group("/posts")
				{
					posts.GET("/:postId", forumHandler.GetPost)
					posts.PUT("/:postId", middleware.RequireRoles("STUDENT", "TEACHER", "ADMIN"), forumHandler.UpdatePost)
					posts.DELETE("/:postId", middleware.RequireRoles("STUDENT", "TEACHER", "ADMIN"), forumHandler.DeletePost)

					// Admin/Teacher actions
					posts.POST("/:postId/pin", middleware.RequireRoles("TEACHER", "ADMIN"), forumHandler.PinPost)
					posts.POST("/:postId/lock", middleware.RequireRoles("TEACHER", "ADMIN"), forumHandler.LockPost)

					// Voting
					posts.POST("/:postId/vote", forumHandler.VotePost)

					// Comments on posts
					posts.POST("/:postId/comments", forumHandler.CreateComment)
					posts.GET("/:postId/comments", forumHandler.ListComments)
				}

				// Comment operations
				comments := forum.Group("/comments")
				{
					comments.PUT("/:commentId", middleware.RequireRoles("STUDENT", "TEACHER", "ADMIN"), forumHandler.UpdateComment)
					comments.DELETE("/:commentId", middleware.RequireRoles("STUDENT", "TEACHER", "ADMIN"), forumHandler.DeleteComment)
					comments.POST("/:commentId/accept", forumHandler.AcceptComment)
					comments.POST("/:commentId/vote", forumHandler.VoteComment)
				}
			}

			aiGroup := auth.Group("/ai")
			{
				// -- Phase 1: Error Diagnosis ------------------------------------------
				// POST /api/v1/ai/attempts/:attemptId/questions/:questionId/diagnose
				aiGroup.POST("/attempts/:attemptId/questions/:questionId/diagnose",
					aiHandler.DiagnoseWrongAnswer)
				aiGroup.GET("/knowledge-graph/global",
					aiHandler.GetGlobalKnowledgeGraph)
				aiGroup.POST("/knowledge-graph/link-global",
					aiHandler.TriggerGlobalLinking)

				// Durable status lookup and live SSE stream for AI jobs.
				aiGroup.GET("/jobs/:jobId/status",
					aiHandler.GetJobStatus())
				aiGroup.GET("/jobs/:jobId/stream",
					aiHandler.StreamJobStatus())

				// Quick Action Panel - Concept Check
				aiGroup.POST("/concept-check",
					aiHandler.GenerateConceptCheck)

				// Quiz Smart Import - Parse raw text into structured questions
				aiGroup.POST("/quizzes/parse-text",
					aiHandler.ParseQuizText)

				// Quiz Smart Import - Parse ANY document file into structured questions
				aiGroup.POST("/quizzes/parse-file",
					aiHandler.ParseQuizFile)

				// Spaced Repetition total due reviews (student dashboard)
				aiGroup.GET("/reviews/total-due-today",
					aiHandler.GetTotalDueReviews)
			}

			// Per-course AI routes (reuse courseId param)
			aiCourses := auth.Group("/courses/:courseId/ai")
			{
				// -- Phase 1: Heatmap --------------------------------------------------
				aiCourses.GET("/heatmap",
					middleware.RequirePermission(permService, "ANALYTICS_VIEW"),
					aiHandler.GetClassHeatmap)

				aiCourses.GET("/my-heatmap",
					aiHandler.GetStudentHeatmap)

				// -- Knowledge Graph ---------------------------------------------------
				aiCourses.POST("/nodes",
					middleware.RequirePermission(permService, "AI_INDEX"),
					aiHandler.CreateKnowledgeNode)

				aiCourses.GET("/nodes",
					aiHandler.ListKnowledgeNodes)

				// -- Phase 2: Quiz Generation ------------------------------------------
				aiCourses.POST("/generate-quiz",
					middleware.RequirePermission(permService, "AI_GENERATE"),
					aiHandler.GenerateQuiz)

				aiCourses.GET("/drafts",
					middleware.RequirePermission(permService, "AI_GENERATE"),
					aiHandler.ListDraftQuestions)

				// -- Phase 2: Spaced Repetition ----------------------------------------
				aiCourses.GET("/reviews/due",
					aiHandler.GetDueReviews)

				aiCourses.POST("/reviews/record",
					aiHandler.RecordReviewResponse)

				aiCourses.GET("/reviews/stats",
					aiHandler.GetReviewStats)

				aiCourses.GET("/knowledge-graph", aiHandler.GetCourseKnowledgeGraph)
				aiCourses.GET("/index-inspection", aiHandler.InspectCourseIndex)

				// "Compact Graph" - teacher-triggered intelligent node consolidation.
				aiCourses.GET("/consolidate-graph/preview",
					middleware.RequirePermission(permService, "AI_INDEX"),
					aiHandler.PreviewGraphConsolidation)
				aiCourses.POST("/consolidate-graph",
					middleware.RequirePermission(permService, "AI_INDEX"),
					aiHandler.ConsolidateGraph)

				aiCourses.GET("/nodes/:nodeId/chunks", aiHandler.GetNodeChunks)
				aiCourses.DELETE("/nodes",
					middleware.RequirePermission(permService, "AI_INDEX"),
					aiHandler.DeleteAllKnowledgeNodes)
				aiCourses.DELETE("/nodes/:nodeId", aiHandler.DeleteKnowledgeNode)

				// -- Graph Teacher Tools ---------------------------------------
				aiCourses.POST("/link-all",
					middleware.RequirePermission(permService, "AI_INDEX"),
					aiHandler.LinkAllNodes)
				aiCourses.GET("/link-all/status",
					aiHandler.GetLinkAllStatus)
				aiCourses.POST("/link-isolated",
					middleware.RequirePermission(permService, "AI_INDEX"),
					aiHandler.LinkIsolatedNodes)
				aiCourses.GET("/link-isolated/status",
					aiHandler.GetLinkIsolatedStatus)
				aiCourses.POST("/graph/edge",
					middleware.RequirePermission(permService, "AI_INDEX"),
					aiHandler.UpsertGraphEdge)
				aiCourses.DELETE("/graph/edge",
					middleware.RequirePermission(permService, "AI_INDEX"),
					aiHandler.DeleteGraphEdge)
			}

			// Quiz draft review (outside course context)
			quizDrafts := auth.Group("/ai/quiz-drafts")
			{
				quizDrafts.POST("/:genId/approve",
					middleware.RequirePermission(permService, "AI_GENERATE"),
					aiHandler.ApproveQuestion)

				quizDrafts.POST("/:genId/reject",
					middleware.RequirePermission(permService, "AI_GENERATE"),
					aiHandler.RejectQuestion)
			}

			// -- Micro-Lessons (Teacher / Admin) ---------------------------
			// Per-course generation triggers + job listing.
			microPerCourse := auth.Group("/courses/:courseId/micro-lessons")
			microPerCourse.Use(middleware.RequirePermission(permService, "AI_GENERATE"))
			{
				microPerCourse.POST("/generate", microLessonHandler.GenerateMicroLessons)
				microPerCourse.GET("/jobs", microLessonHandler.ListJobs)
			}

			// Single-job + per-lesson actions (course is implied by the lesson row).
			microGroup := auth.Group("/micro-lessons")
			microGroup.Use(middleware.RequirePermission(permService, "AI_GENERATE"))
			{
				microGroup.GET("/jobs/:jobId", microLessonHandler.GetJob)
				microGroup.PUT("/:lessonId", microLessonHandler.UpdateLesson)
				microGroup.POST("/:lessonId/publish", microLessonHandler.PublishLesson)
				microGroup.DELETE("/:lessonId", microLessonHandler.DeleteLesson)
			}

			// -- Micro-Quizzes (Teacher / Admin) ---------------------------
			microQuizPerCourse := auth.Group("/courses/:courseId/micro-quizzes")
			microQuizPerCourse.Use(middleware.RequirePermission(permService, "AI_GENERATE"))
			{
				microQuizPerCourse.POST("/generate", microQuizHandler.GenerateMicroQuizzes)
				microQuizPerCourse.GET("/jobs", microQuizHandler.ListJobs)
			}

			microQuizGroup := auth.Group("/micro-quizzes")
			microQuizGroup.Use(middleware.RequirePermission(permService, "AI_GENERATE"))
			{
				microQuizGroup.GET("/jobs/:jobId", microQuizHandler.GetJob)
				microQuizGroup.PUT("/:quizId", microQuizHandler.UpdateQuiz)
				microQuizGroup.POST("/:quizId/publish", microQuizHandler.PublishQuiz)
				microQuizGroup.DELETE("/:quizId", microQuizHandler.DeleteQuiz)
			}

			// -- Section Overview (Teacher / Admin) ------------------------
			// Per-section trigger and job listing routes.
			sectionOverviewPerSection := auth.Group("/courses/:courseId/sections/:sectionId")
			sectionOverviewPerSection.Use(middleware.RequirePermission(permService, "AI_GENERATE"))
			{
				sectionOverviewPerSection.POST("/overview/generate", sectionOverviewHandler.GenerateOverview)
				sectionOverviewPerSection.GET("/overview/jobs", sectionOverviewHandler.ListJobs)
			}

			// Single-job + lesson/quiz CRUD (section implied by the job row).
			sectionOverviewGroup := auth.Group("/section-overview")
			sectionOverviewGroup.Use(middleware.RequirePermission(permService, "AI_GENERATE"))
			{
				sectionOverviewGroup.GET("/jobs/:jobId", sectionOverviewHandler.GetJob)
				sectionOverviewGroup.DELETE("/jobs/:jobId", sectionOverviewHandler.DeleteJob)
				sectionOverviewGroup.PUT("/lessons/:lessonId", sectionOverviewHandler.UpdateLesson)
				sectionOverviewGroup.POST("/lessons/:lessonId/publish", sectionOverviewHandler.PublishLesson)
				sectionOverviewGroup.PUT("/quizzes/:quizId", sectionOverviewHandler.UpdateQuiz)
				sectionOverviewGroup.POST("/quizzes/:quizId/publish", sectionOverviewHandler.PublishQuiz)
			}

			// -- Personalized Learning Engine ------------------------
			personalizedLearning := auth.Group("/personalized-learning")
			{
				// Track learning events
				personalizedLearning.POST("/events", personalizedLearningHandler.TrackLearningEvent)

				// Student APIs
				personalizedLearning.GET("/students/:studentId/skills/overview", personalizedLearningHandler.GetStudentSkillsOverview)
				personalizedLearning.GET("/students/:studentId/recommendations/daily", personalizedLearningHandler.GetDailyRecommendations)
				personalizedLearning.GET("/students/:studentId/recommendations/discover-courses", personalizedLearningHandler.GetDiscoverCoursesRecommendations)
				personalizedLearning.GET("/students/:studentId/trajectory", personalizedLearningHandler.GetLearningTrajectory)
			}

			// AI only returns an editable draft. It has no write access to
			// competency frameworks, course outcomes, or assessment mappings.
			auth.POST("/competency-suggestions", competencyAIHandler.Suggest)
		}

		// -- Internal callbacks (AI service -> LMS) -------------------------
		// Authenticated via shared service secret only - never reachable
		// with user JWTs because the path lives outside the auth group.
		internalAI := v1.Group("/internal")
		internalAI.Use(middleware.ServiceOnlyMiddleware(cfg.AIConf.Secret))
		{
			internalAI.GET("/sections/:sectionId/contents", courseHandler.InternalGetSectionContents)
			internalAI.GET("/contents/:contentId/hierarchy", courseHandler.InternalGetContentHierarchy)
			internalAI.GET("/quizzes/:quizId/index-source", handler.NewQuizIndexHandler(quizService).Source)

			// Skill-based personalization payload for recommender-service
			internalAI.GET("/students/:studentId/skill-profile", personalizedLearningHandler.InternalGetStudentSkillProfile)
		}

		internal := v1.Group("/internal/micro-lessons")
		internal.Use(middleware.ServiceOnlyMiddleware(cfg.AIConf.Secret))
		{
			internal.POST("/status", microLessonHandler.CallbackStatus)
			internal.POST("/lessons", microLessonHandler.CallbackLessons)
		}

		internalQuiz := v1.Group("/internal/micro-quizzes")
		internalQuiz.Use(middleware.ServiceOnlyMiddleware(cfg.AIConf.Secret))
		{
			internalQuiz.POST("/status", microQuizHandler.CallbackStatus)
			internalQuiz.POST("/quizzes", microQuizHandler.CallbackQuizzes)
		}

		// -- Section Overview internal callbacks (AI service -> LMS) -----
		internalOverview := v1.Group("/internal/section-overview")
		internalOverview.Use(middleware.ServiceOnlyMiddleware(cfg.AIConf.Secret))
		{
			internalOverview.POST("/status", sectionOverviewHandler.CallbackStatus)
			internalOverview.POST("/results", sectionOverviewHandler.CallbackResults)
		}
	}

	// Start server
	srv := &http.Server{
		Addr:              fmt.Sprintf(":%s", cfg.App.Port),
		Handler:           router,
		BaseContext:       func(net.Listener) context.Context { return workerCtx },
		ReadHeaderTimeout: 20 * time.Second,
		ReadTimeout:       cfg.Server.ReadTimeout,
		WriteTimeout:      cfg.Server.WriteTimeout,
		IdleTimeout:       cfg.Server.IdleTimeout,
	}

	// Graceful shutdown
	go func() {
		logger.Info(fmt.Sprintf("Starting LMS server on port %s", cfg.App.Port))
		logger.Info(fmt.Sprintf("Environment: %s", cfg.App.Env))

		if cfg.App.Env == "production" {
			logger.Info("Swagger docs: https://bdc.hpcc.vn/lmsapidocs/swagger/index.html")
			logger.Info("Mock JWT: https://bdc.hpcc.vn/lmsapidocs/mock-jwt")
		} else {
			logger.Info("Swagger docs: http://localhost:3000/lmsapidocs/swagger/index.html")
			logger.Info("Mock JWT: http://localhost:3000/lmsapidocs/mock-jwt")
		}

		if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			logger.Fatal("Failed to start server", err)
		}
	}()

	// Wait for interrupt signal
	quit := make(chan os.Signal, 1)
	signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM)
	<-quit

	logger.Info("Shutting down server...")
	stopWorkers()

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	if err := srv.Shutdown(ctx); err != nil {
		logger.Warn("HTTP drain timed out; closing active connections")
		_ = srv.Close()
	}

	stopWorkers()
	stopped := make(chan struct{})
	go func() { workers.Wait(); close(stopped) }()
	select {
	case <-stopped:
	case <-ctx.Done():
		logger.Warn("Worker drain timed out")
	}

	logger.Info("Server exited")
}
