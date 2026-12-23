package shop
import "github.com/gin-gonic/gin"
import "net/http"
func auth(c *gin.Context) {}
func Refund(c *gin.Context) { id := c.Param("id"); _ = c.GetHeader("X-Request"); service := &OrderService{}; service.Refund(id) }
func Orders(c *gin.Context) { _ = c.Query("page"); _ = c.DefaultQuery("limit", "10"); _ = c.ShouldBindJSON(&struct{}{}); http.Get("https://shipping.example.test/orders") }
func Update(c *gin.Context) { _ = c.PostForm("name"); _ = c.DefaultPostForm("state", "new"); service := &OrderService{}; service.Update("x") }
func routes(r *gin.Engine) { r.Use(auth); api := r.Group("/api"); v1 := api.Group("/v1"); v1.POST("/orders/:id/refund", Refund); v1.GET("/orders", Orders); public := gin.New(); public.POST("/open", Update) }
func httpRoutes() { http.HandleFunc("GET /health", Health) }
func Health(w http.ResponseWriter, r *http.Request) {}
